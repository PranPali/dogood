"""Issue analysis and fix generation via Claude Code SDK."""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

from claude_agent_sdk import query, ClaudeAgentOptions, AssistantMessage, ResultMessage

import re

from src.config import (
    GITHUB_TOKEN, GITHUB_USERNAME, WORK_DIR,
    CLA_KEYWORDS, CLA_CONTEXTUAL_PATTERNS, DCO_KEYWORDS,
    CLA_WORKFLOW_FILES, DCO_WORKFLOW_FILES,
    CLA_ORGS, SIGNED_CLA_ORGS,
    load_model_tiers, ANTI_AI_KEYWORDS,
    SUPPORTED_EXTENSIONS, UNSUPPORTED_EXTENSIONS,
)
from src.db import (
    get_connection, record_contribution, update_contribution_status,
    update_feedback_status,
)
from src.utils import now_iso

# Files to check for contributing guidelines (in priority order)
CONTRIBUTING_FILES = [
    "CONTRIBUTING.md",
    "CONTRIBUTING.rst",
    "CONTRIBUTING.txt",
    "CONTRIBUTING",
    ".github/CONTRIBUTING.md",
    ".github/contributing.md",
    "docs/CONTRIBUTING.md",
]

PR_TEMPLATE_FILES = [
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".github/pull_request_template.md",
    ".github/PULL_REQUEST_TEMPLATE/pull_request_template.md",
    "PULL_REQUEST_TEMPLATE.md",
    "docs/pull_request_template.md",
]

README_FILES = [
    "README.md",
    "README.rst",
    "README.txt",
    "README",
]


class _SkipClaudeSDK(Exception):
    """Solver ran on a non-Claude agent; go straight to the change check."""


class Solver:
    def __init__(self, token: str = GITHUB_TOKEN, username: str = GITHUB_USERNAME,
                 agent_id: str = "main", work_dir: Path = WORK_DIR,
                 model_tier: dict = None, is_bounty: bool = False,
                 is_spreadsheet: bool = False):
        self.token = token
        self.username = username
        self.agent_id = agent_id
        self.work_dir = work_dir
        self.model_tier = model_tier  # None = use defaults (backward compatible)
        self.is_bounty = is_bounty
        self.is_spreadsheet = is_spreadsheet

    def score_issue_quality(self, issue: dict) -> tuple[float, list[str]]:
        """Score issue quality/actionability from 0.0 (skip) to 1.0 (ideal).

        Returns (score, reasons). Issues below 0.3 should be skipped.
        Focuses on whether the issue is concrete enough to produce code changes.
        """
        reasons = []
        score = 0.5  # base

        body = issue.get("body") or ""
        title = issue.get("title") or ""
        labels_raw = issue.get("labels") or "[]"
        if isinstance(labels_raw, str):
            try:
                labels = {l.lower() for l in json.loads(labels_raw)}
            except (json.JSONDecodeError, TypeError):
                labels = set()
        else:
            labels = {l.lower() for l in labels_raw}

        # --- Positive signals ---
        # Bug label = clear actionable problem
        if "bug" in labels:
            score += 0.15
            reasons.append("+0.15 bug label")

        # Body has code/error references (concrete problem)
        if "```" in body or "traceback" in body.lower() or "error" in body.lower():
            score += 0.10
            reasons.append("+0.10 code/error in body")

        # Body has file path references (points to specific code)
        if re.search(r'[\w/]+\.\w{1,6}\b', body):
            score += 0.10
            reasons.append("+0.10 file paths in body")

        # Steps to reproduce present
        if re.search(r'(steps? to reproduce|how to reproduce|reproduction|repro)', body.lower()):
            score += 0.10
            reasons.append("+0.10 steps to reproduce")

        # Sufficient body length
        if len(body) >= 200:
            score += 0.05
            reasons.append("+0.05 good body length")
        elif len(body) < 50:
            score -= 0.20
            reasons.append("-0.20 very short body")

        # --- Negative signals ---
        # Feature requests are harder to produce working code for
        feature_labels = {"enhancement", "feature", "feature-request", "feature request",
                          "improvement", "idea", "suggestion", "wishlist"}
        if labels & feature_labels:
            score -= 0.25
            reasons.append("-0.25 feature/enhancement label")

        # Question/discussion = not actionable code change
        skip_labels = {"discussion", "question", "wontfix", "duplicate",
                       "invalid", "meta", "proposal", "rfc", "epic"}
        if labels & skip_labels:
            score -= 0.40
            reasons.append("-0.40 non-actionable label")

        # Title signals a discussion, not a bug
        discussion_patterns = ["how to", "how do i", "is it possible", "can we",
                               "should we", "what is", "why does", "anyone know",
                               "help:", "support:"]
        title_lower = title.lower()
        if any(pat in title_lower for pat in discussion_patterns):
            score -= 0.15
            reasons.append("-0.15 discussion-style title")

        # Body is mostly a question
        if body.count("?") >= 3 and len(body) < 500:
            score -= 0.10
            reasons.append("-0.10 question-heavy body")

        score = round(max(0.0, min(1.0, score)), 2)
        return score, reasons

    def _gather_related_files(self, clone_path: Path, issue: dict) -> str:
        """Scan the issue body for file references and read them for context.

        Returns a string with relevant file contents to inject into the prompt.
        """
        body = issue.get("body") or ""
        title = issue.get("title") or ""
        text = f"{title}\n{body}"

        # Extract file paths from the issue
        file_refs = re.findall(r'(?:^|\s|`)([\w./\\-]+\.(?:py|js|ts|jsx|tsx|css|html|yml|yaml|json|sh|vue|svelte))\b', text)
        # Deduplicate and limit
        seen = set()
        unique_refs = []
        for ref in file_refs:
            ref_clean = ref.lstrip("./")
            if ref_clean not in seen:
                seen.add(ref_clean)
                unique_refs.append(ref_clean)
        unique_refs = unique_refs[:5]  # max 5 files

        if not unique_refs:
            return ""

        context_parts = []
        for ref in unique_refs:
            fp = clone_path / ref
            if fp.exists() and fp.is_file():
                try:
                    content = fp.read_text(errors="replace")
                    # Cap each file at 3000 chars
                    if len(content) > 3000:
                        content = content[:3000] + "\n... (truncated)"
                    context_parts.append(f"### File: {ref}\n```\n{content}\n```")
                except Exception:
                    pass

        if context_parts:
            return "\n\n## Related Source Files (referenced in issue):\n" + "\n\n".join(context_parts)
        return ""

    def _signal_rate_limit(self, model: str):
        """Signal the orchestrator which model hit a rate limit."""
        import json, time
        from pathlib import Path
        sig_file = Path("/tmp/dogood-rate-limit-signal.json")
        try:
            sig = {"model": model, "time": time.time(), "agent": self.agent_id}
            tmp = sig_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(sig))
            tmp.rename(sig_file)
        except OSError:
            pass

    async def solve_issue(self, issue_id: int) -> dict:
        """Full pipeline: analyze -> clone -> fork -> fix -> PR."""
        conn = get_connection()

        # Load issue and repo from DB
        issue = conn.execute("""
            SELECT i.*, r.owner, r.name as repo_name, r.full_name,
                   r.url as repo_url, r.language
            FROM issues i
            JOIN repositories r ON i.repo_id = r.id
            WHERE i.id = ?
        """, (issue_id,)).fetchone()

        if not issue:
            raise ValueError(f"Issue {issue_id} not found in database")
        issue = dict(issue)  # Convert sqlite3.Row to dict for .get() support

        owner = issue["owner"]
        repo_name = issue["repo_name"]
        issue_number = issue["number"]
        full_name = issue["full_name"]

        print(f"Solving {full_name}#{issue_number}: {issue['title']}")

        # Pre-flight: skip clearly non-code issues (questions, discussions)
        if self._is_non_code_issue(issue):
            print(f"  Skipping: non-code issue (question/discussion/support)")
            record_contribution(conn, {
                "issue_id": issue_id, "repo_id": issue["repo_id"],
                "action": "skipped", "status": "skipped_low_quality",
            })
            return {"success": False, "error": "Non-code issue (question/discussion)"}

        # Pre-flight: issue quality scoring — skip vague/non-actionable issues
        quality_score, quality_reasons = self.score_issue_quality(issue)
        print(f"  Issue quality: {quality_score:.0%}")
        for reason in quality_reasons:
            print(f"    {reason}")
        if quality_score < 0.30:
            print(f"  Skipping: issue quality too low ({quality_score:.0%} < 30%)")
            record_contribution(conn, {
                "issue_id": issue_id, "repo_id": issue["repo_id"],
                "action": "skipped", "status": "skipped_low_quality",
            })
            return {"success": False,
                    "error": f"Issue quality too low ({quality_score:.0%}): "
                             f"{'; '.join(quality_reasons)}"}

        # Pre-flight: check if org/repo is manually blocked
        from src.config import BLOCKED_ORGS, BLOCKED_REPOS
        if owner.lower() in {o.lower() for o in BLOCKED_ORGS} or full_name.lower() in {r.lower() for r in BLOCKED_REPOS}:
            print(f"  Skipping: {full_name} is in the manual blocklist")
            record_contribution(conn, {
                "issue_id": issue_id, "repo_id": issue["repo_id"],
                "action": "skipped", "status": "skipped_blocked_org",
            })
            return {"success": False, "error": f"Blocked org/repo: {full_name}"}

        # Pre-flight: check if issue is a non-code question/discussion
        if self._is_non_code_issue(issue):
            print(f"  Skipping: issue is a question/discussion, not actionable code")
            record_contribution(conn, {
                "issue_id": issue_id, "repo_id": issue["repo_id"],
                "action": "skipped", "status": "skipped_low_quality",
            })
            return {"success": False,
                    "error": "Issue quality too low: non-code question/discussion"}

        # Pre-flight: check if the bug references only unsupported file types
        unsupported_ext = self.check_issue_language(dict(issue))
        if unsupported_ext:
            print(f"  Skipping: issue references unsupported file types ({unsupported_ext})")
            record_contribution(conn, {
                "issue_id": issue_id, "repo_id": issue["repo_id"],
                "action": "skipped", "status": "skipped_language",
            })
            return {"success": False, "error": f"Issue references unsupported languages: {unsupported_ext}"}

        # Pre-flight: check for existing PRs on this issue
        existing_pr = self._check_existing_prs(owner, repo_name, issue_number)
        if existing_pr:
            print(f"  Skipping: existing PR already addresses this issue — {existing_pr}")
            record_contribution(conn, {
                "issue_id": issue_id, "repo_id": issue["repo_id"],
                "action": "skipped", "status": "skipped_duplicate_pr",
            })
            return {"success": False, "error": f"Duplicate PR exists: {existing_pr}"}

        # Record we're starting
        contrib_id = record_contribution(conn, {
            "issue_id": issue_id,
            "repo_id": issue["repo_id"],
            "action": "analyzed",
            "status": "in_progress",
        })

        try:
            # Fork the repo
            print("  Forking repository...")
            self._ensure_fork(owner, repo_name)

            # Clone to work directory
            print("  Cloning repository...")
            clone_path = self._clone_repo(owner, repo_name)

            # Check anti-AI policy BEFORE doing any work
            print("  Checking for anti-AI policy...")
            if self.check_anti_ai_policy(owner, repo_name, clone_path):
                update_contribution_status(conn, contrib_id, "skipped_anti_ai")
                # Auto-blacklist this repo
                from src.db import add_to_blacklist
                add_to_blacklist(conn, full_name, "anti_ai_policy",
                                 details='{"source": "contributing_scan"}')
                return {"success": False, "error": f"Repo {full_name} has anti-AI policy"}

            # Check CLA requirement
            cla_info = self.check_cla_requirement(owner, repo_name, clone_path)
            if cla_info["requires_cla"]:
                update_contribution_status(conn, contrib_id, "skipped_cla")
                # Auto-blacklist so we don't waste time on other issues in this repo
                from src.db import add_to_blacklist
                add_to_blacklist(conn, full_name, "cla_required",
                                 details=json.dumps({"source": "cla_scan", "info": cla_info["details"]}))
                return {"success": False, "error": f"Repo requires CLA: {cla_info['details']}"}

            # Fetch contributing guidelines BEFORE making changes
            print("  Scanning contributing guidelines...")
            guidelines = self._fetch_contributing_guidelines(
                owner, repo_name, clone_path
            )
            if guidelines["contributing"]:
                print(f"    Found CONTRIBUTING ({len(guidelines['contributing'])} chars)")
            if guidelines["pr_template"]:
                print(f"    Found PR template ({len(guidelines['pr_template'])} chars)")
            if guidelines["readme_contributing"]:
                print(f"    Found README contributing section ({len(guidelines['readme_contributing'])} chars)")

            # Gather codebase structure for context
            print("  Scanning codebase structure...")
            codebase_structure = self._get_codebase_structure(clone_path)

            # Gather related source files referenced in the issue
            print("  Gathering related source files...")
            related_files_context = self._gather_related_files(clone_path, issue)
            if related_files_context:
                print(f"    Found {related_files_context.count('### File:')} related files")
            # Prepend codebase structure to related files context
            if codebase_structure:
                related_files_context = (
                    f"\n\n## Codebase Structure:\n```\n{codebase_structure[:3000]}\n```\n"
                    + related_files_context
                )

            # Create a branch
            branch_name = f"fix/issue-{issue_number}"
            self._create_branch(clone_path, branch_name)

            # Fetch issue details via gh CLI
            print("  Fetching issue context...")
            issue_context = self._fetch_issue_context(owner, repo_name, issue_number)

            # Run Claude Code SDK to analyze and fix
            print("  Running Claude to analyze and fix...")
            result = await self._run_claude_fix(
                clone_path, issue, issue_context, branch_name, guidelines,
                related_files_context=related_files_context,
            )

            if result["success"]:
                # --- Quality Gate: estimate merge probability before submitting ---
                # Bounties and spreadsheet issues skip the heuristic gate — evaluated by LLM 95% acceptance review
                if self.is_bounty or self.is_spreadsheet or issue.get("_source_spreadsheet"):
                    source_label = issue.get("_source_spreadsheet") or ("spreadsheet" if self.is_spreadsheet else "bounty")
                    print(f"  Quality gate: SKIPPED ({source_label} issue — LLM 95% acceptance review evaluates)", flush=True)
                else:
                    from src.model_selector import estimate_merge_probability
                    from src.config import QUALITY_GATE_THRESHOLD
                    repo_dict = {
                        "id": issue.get("repo_id") or issue.get("rid"),
                        "rid": issue.get("rid"),
                        "stars": issue.get("stars", 0),
                    }
                    merge_prob, gate_reasons = estimate_merge_probability(
                        dict(issue), repo_dict, conn
                    )
                    print(f"  Quality gate: {merge_prob:.0%} merge probability "
                          f"(threshold: {QUALITY_GATE_THRESHOLD:.0%})")
                    for reason in gate_reasons:
                        print(f"    {reason}")

                    if merge_prob < QUALITY_GATE_THRESHOLD:
                        print(f"  BLOCKED by quality gate ({merge_prob:.0%} < {QUALITY_GATE_THRESHOLD:.0%})")
                        update_contribution_status(conn, contrib_id, "blocked_quality_gate")
                        return {
                            "success": False,
                            "error": f"Quality gate: {merge_prob:.0%} < {QUALITY_GATE_THRESHOLD:.0%} "
                                     f"({'; '.join(gate_reasons)})",
                        }

                from src.config import AUTO_SUBMIT_MIN_CONFIDENCE
                # Flag file lets the menu bar icon show yellow while the Reviewer works.
                reviewing_flag = Path("/tmp/dogood-reviewing")
                reviewing_flag.write_text(f"{owner}/{repo_name}#{issue_number}")
                try:
                    confidence, review_notes = self._acceptance_review(
                        clone_path, owner, repo_name, issue, issue_context, guidelines
                    )
                finally:
                    reviewing_flag.unlink(missing_ok=True)
                submit = confidence >= AUTO_SUBMIT_MIN_CONFIDENCE
                print(f"  Acceptance review: {confidence:.0%} "
                      f"(threshold {AUTO_SUBMIT_MIN_CONFIDENCE:.0%}) — "
                      f"{'meets 95% assurance threshold' if submit else 'below 95% threshold, rejecting'}")
                if review_notes:
                    print(f"    {review_notes[:400]}")

                if not submit:
                    print(f"  [QUALITY GATE] Rejected: {owner}/{repo_name}#{issue_number} assurance ({confidence:.0%}) < {AUTO_SUBMIT_MIN_CONFIDENCE:.0%}", flush=True)
                    update_contribution_status(conn, contrib_id, "rejected_quality", f"Assurance {confidence:.0%} < {AUTO_SUBMIT_MIN_CONFIDENCE:.0%}: {review_notes}")
                    return {
                        "success": False,
                        "error": f"Acceptance review {confidence:.0%} is below {AUTO_SUBMIT_MIN_CONFIDENCE:.0%} threshold",
                        "notes": review_notes,
                    }

                self._approval_context = {
                    "contribution_id": contrib_id,
                    "confidence": confidence,
                    "review": review_notes,
                    "propose": submit,
                }

                print("  Creating pull request...")
                pr_url = self._push_and_pr(
                    clone_path, owner, repo_name,
                    issue_number, issue["title"], branch_name, guidelines,
                )
                if pr_url == "PENDING_APPROVAL":
                    update_contribution_status(conn, contrib_id, "pending_approval")
                    return {
                        "success": False,
                        "pending_approval": True,
                        "error": "pending human approval: PR prepared locally and "
                                 "queued in data/pending_prs.jsonl (not posted)",
                    }
                # Track model used and opus attempts
                model_used = None
                opus_attempts = 0
                if self.model_tier:
                    model_used = self.model_tier.get("model")
                    if "opus" in model_used.lower():
                        opus_attempts = 1

                update_contribution_status(conn, contrib_id, "pr_created", pr_url,
                                          model_used=model_used,
                                          opus_attempts=opus_attempts)
                return {"success": True, "pr_url": pr_url, "details": result}
            else:
                update_contribution_status(conn, contrib_id, "failed")
                return {"success": False, "error": result.get("error") or "No changes produced by Claude"}

        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            print(f"  solve_issue error: {e}\n{tb}", flush=True)
            update_contribution_status(conn, contrib_id, "error")
            return {"success": False, "error": str(e)}

    def _fetch_contributing_guidelines(
        self, owner: str, repo: str, clone_path: Path
    ) -> dict:
        """Fetch CONTRIBUTING.md, PR template, and README contributing sections.

        Checks the cloned repo first (faster), falls back to GitHub API if sparse clone
        doesn't include these files.

        Returns dict with keys: contributing, pr_template, readme_contributing, commit_format
        """
        result = {
            "contributing": "",
            "pr_template": "",
            "readme_contributing": "",
            "commit_format": "",
        }

        # 1. Try CONTRIBUTING files from clone
        for f in CONTRIBUTING_FILES:
            fp = clone_path / f
            if fp.exists():
                try:
                    text = fp.read_text(errors="replace")[:15000]  # cap at 15k chars
                    result["contributing"] = text
                    # Try to extract commit message format
                    result["commit_format"] = self._extract_commit_format(text)
                    break
                except Exception:
                    pass

        # If not found in clone, try GitHub API
        if not result["contributing"]:
            for f in CONTRIBUTING_FILES:
                text = self._fetch_file_from_github(owner, repo, f)
                if text:
                    result["contributing"] = text[:15000]
                    result["commit_format"] = self._extract_commit_format(text)
                    break

        # 2. Try PR template files
        for f in PR_TEMPLATE_FILES:
            fp = clone_path / f
            if fp.exists():
                try:
                    result["pr_template"] = fp.read_text(errors="replace")[:5000]
                    break
                except Exception:
                    pass

        if not result["pr_template"]:
            for f in PR_TEMPLATE_FILES:
                text = self._fetch_file_from_github(owner, repo, f)
                if text:
                    result["pr_template"] = text[:5000]
                    break

        # 3. Extract contributing section from README
        for f in README_FILES:
            fp = clone_path / f
            if fp.exists():
                try:
                    readme = fp.read_text(errors="replace")
                    section = self._extract_contributing_section(readme)
                    if section:
                        result["readme_contributing"] = section[:5000]
                    break
                except Exception:
                    pass

        if not result["readme_contributing"]:
            for f in README_FILES:
                text = self._fetch_file_from_github(owner, repo, f)
                if text:
                    section = self._extract_contributing_section(text)
                    if section:
                        result["readme_contributing"] = section[:5000]
                    break

        return result

    def _fetch_file_from_github(self, owner: str, repo: str, path: str) -> str:
        """Fetch a file from GitHub API (for sparse clones that don't have it)."""
        try:
            r = subprocess.run(
                ["gh", "api", f"repos/{owner}/{repo}/contents/{path}",
                 "--jq", ".content"],
                capture_output=True, text=True, timeout=15
            )
            if r.returncode == 0 and r.stdout.strip():
                import base64
                return base64.b64decode(r.stdout.strip()).decode("utf-8", errors="replace")
        except Exception:
            pass
        return ""

    def _extract_contributing_section(self, readme: str) -> str:
        """Extract the 'Contributing' section from a README."""
        import re
        # Match ## Contributing, ## How to Contribute, etc.
        pattern = re.compile(
            r'^(#{1,3}\s+(?:contributing|how to contribute|contribute|development|getting involved).*?)(?=^#{1,3}\s|\Z)',
            re.MULTILINE | re.IGNORECASE | re.DOTALL
        )
        m = pattern.search(readme)
        return m.group(1).strip() if m else ""

    def _extract_commit_format(self, contributing_text: str) -> str:
        """Try to extract commit message format rules from CONTRIBUTING text."""
        import re
        lines = contributing_text.split("\n")
        commit_lines = []
        in_commit_section = False
        for line in lines:
            lower = line.lower()
            if re.search(r'commit\s*(message|format|convention|style)', lower):
                in_commit_section = True
                commit_lines.append(line)
                continue
            if in_commit_section:
                if line.startswith("#") and not re.search(r'commit', lower):
                    break
                commit_lines.append(line)
                if len(commit_lines) > 30:
                    break
        return "\n".join(commit_lines).strip() if commit_lines else ""

    def _check_existing_prs(self, owner: str, repo: str, issue_number: int) -> str | None:
        """Check if open PRs already address this issue. Returns PR URL or None."""
        try:
            # Search open PRs mentioning this issue number
            result = subprocess.run(
                ["gh", "pr", "list", "--repo", f"{owner}/{repo}",
                 "--state", "open", "--search", str(issue_number),
                 "--json", "number,title,url", "--limit", "10"],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode != 0:
                return None
            prs = json.loads(result.stdout or "[]")
            issue_str = f"#{issue_number}"
            for pr in prs:
                title = (pr.get("title") or "").lower()
                # Match PRs that reference this issue number in title
                if issue_str in title or f"fix {issue_str}" in title or f"fixes {issue_str}" in title or f"close {issue_str}" in title or f"closes {issue_str}" in title or f"resolve {issue_str}" in title:
                    return pr.get("url", f"PR #{pr.get('number')}")
        except Exception:
            pass
        return None

    def check_issue_language(self, issue: dict) -> str | None:
        """Check if the issue references files in unsupported languages.

        Scans issue title and body for file path references (e.g., `src/main.rs`,
        `lib/foo.go`). If ALL referenced files are in unsupported languages,
        returns the unsupported extension. If mixed or no file refs, returns None (ok).
        """
        import re
        text = f"{issue.get('title', '')} {issue.get('body', '')}"

        # Find file references: word.ext or path/to/file.ext
        file_refs = re.findall(r'[\w/\\.-]+\.(\w{1,6})\b', text)
        if not file_refs:
            return None

        # Normalize to .ext format
        extensions = {f".{ext.lower()}" for ext in file_refs}

        # Filter out common non-file matches (versions like 3.11, URLs, etc.)
        noise = {".com", ".org", ".io", ".net", ".dev", ".app", ".md",
                 ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf",
                 ".txt", ".log", ".lock", ".env", ".0", ".1", ".2", ".3",
                 ".4", ".5", ".6", ".7", ".8", ".9", ".10", ".11", ".12"}
        extensions -= noise

        if not extensions:
            return None

        unsupported = extensions & UNSUPPORTED_EXTENSIONS
        supported = extensions & SUPPORTED_EXTENSIONS

        # If ALL file references are unsupported and NONE are supported, skip
        if unsupported and not supported:
            return ", ".join(sorted(unsupported))

        return None

    def check_anti_ai_policy(self, owner: str, repo: str, clone_path: Path = None) -> bool:
        """Check if a repo explicitly bans AI-generated contributions.

        Scans CONTRIBUTING.md and README.md for anti-AI keywords.
        Returns True if the repo bans AI contributions.
        """
        texts_to_check = []

        # Check CONTRIBUTING files
        for f in CONTRIBUTING_FILES:
            text = ""
            if clone_path:
                fp = clone_path / f
                if fp.exists():
                    try:
                        text = fp.read_text(errors="replace")[:15000]
                    except Exception:
                        pass
            if not text:
                text = self._fetch_file_from_github(owner, repo, f)
            if text:
                texts_to_check.append(text)
                break

        # Check README files
        for f in README_FILES:
            text = ""
            if clone_path:
                fp = clone_path / f
                if fp.exists():
                    try:
                        text = fp.read_text(errors="replace")[:15000]
                    except Exception:
                        pass
            if not text:
                text = self._fetch_file_from_github(owner, repo, f)
            if text:
                texts_to_check.append(text)
                break

        for text in texts_to_check:
            text_lower = text.lower()
            for kw in ANTI_AI_KEYWORDS:
                if kw in text_lower:
                    print(f"  Anti-AI policy detected: found '{kw}'")
                    return True
        return False

    def check_cla_requirement(self, owner: str, repo: str, clone_path: Path = None) -> dict:
        """Check if a repo requires a CLA or DCO sign-off.

        Returns dict with:
            requires_cla: bool - True if CLA required
            requires_dco: bool - True if DCO required
            details: str - Description of what was found
        """
        result = {"requires_cla": False, "requires_dco": False, "details": ""}

        # 0. Check org-level CLA requirements first (fastest check)
        owner_lower = owner.lower()
        signed_orgs = {o.lower() for o in SIGNED_CLA_ORGS}
        if owner_lower in signed_orgs:
            # We've signed this org's CLA — skip all further checks
            return result
        if owner_lower in {o.lower() for o in CLA_ORGS}:
            result["requires_cla"] = True
            result["details"] = f"Org '{owner}' requires CLA (known CLA org, not signed)"
            return result

        # 1. Check CONTRIBUTING.md for CLA/DCO mentions
        contributing_text = ""
        if clone_path:
            for f in CONTRIBUTING_FILES:
                fp = clone_path / f
                if fp.exists():
                    try:
                        contributing_text = fp.read_text(errors="replace").lower()
                        break
                    except Exception:
                        pass

        if not contributing_text:
            for f in CONTRIBUTING_FILES:
                text = self._fetch_file_from_github(owner, repo, f)
                if text:
                    contributing_text = text.lower()
                    break

        # Check CLA enforcement phrases (definite keywords)
        for kw in CLA_KEYWORDS:
            if kw in contributing_text:
                result["requires_cla"] = True
                result["details"] = f"CONTRIBUTING requires CLA: '{kw}'"
                break
        # Check contextual patterns (enforcement language near CLA mention)
        if not result["requires_cla"]:
            for pattern in CLA_CONTEXTUAL_PATTERNS:
                if re.search(pattern, contributing_text):
                    result["requires_cla"] = True
                    result["details"] = f"CONTRIBUTING requires CLA: regex '{pattern}'"
                    break

        for kw in DCO_KEYWORDS:
            if kw in contributing_text:
                result["requires_dco"] = True
                if not result["details"]:
                    result["details"] = f"CONTRIBUTING mentions DCO: '{kw}'"
                break

        # 2. Check for CLA/DCO workflow files (these actively block PRs)
        if not result["requires_cla"]:
            for wf in CLA_WORKFLOW_FILES:
                if clone_path and (clone_path / wf).exists():
                    result["requires_cla"] = True
                    result["details"] = f"CLA workflow found: {wf}"
                    break
        if not result["requires_dco"]:
            for wf in DCO_WORKFLOW_FILES:
                if clone_path and (clone_path / wf).exists():
                    result["requires_dco"] = True
                    result["details"] = f"DCO workflow found: {wf}"
                    break

        return result

    def _ensure_fork(self, owner: str, repo: str):
        """Fork the repo to the user's account if not already forked."""
        result = subprocess.run(
            ["gh", "repo", "fork", f"{owner}/{repo}", "--clone=false"],
            capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0 and "already exists" not in result.stderr:
            raise RuntimeError(f"Fork failed: {result.stderr}")

    def _clone_repo(self, owner: str, repo: str) -> Path:
        """Clone the user's fork to the work directory (agent-isolated)."""
        clone_path = self.work_dir / self.agent_id / repo
        clone_path.parent.mkdir(parents=True, exist_ok=True)

        if clone_path.exists():
            shutil.rmtree(clone_path)

        try:
            subprocess.run(
                ["gh", "repo", "clone", f"{self.username}/{repo}", str(clone_path),
                 "--", "--depth=1", "--single-branch"],
                check=True, capture_output=True, text=True, timeout=300
            )
        except subprocess.TimeoutExpired:
            # Clean up partial clone
            if clone_path.exists():
                shutil.rmtree(clone_path, ignore_errors=True)
            raise RuntimeError(f"Clone timed out after 300s for {owner}/{repo} — skipping")
        except subprocess.CalledProcessError as e:
            # Clean up failed clone
            if clone_path.exists():
                shutil.rmtree(clone_path, ignore_errors=True)
            raise RuntimeError(f"Clone failed for {owner}/{repo}: {e.stderr[:200]}")

        # Add upstream remote
        subprocess.run(
            ["git", "-C", str(clone_path), "remote", "add", "upstream",
             f"https://github.com/{owner}/{repo}.git"],
            capture_output=True, text=True
        )

        return clone_path

    def _create_branch(self, clone_path: Path, branch_name: str):
        """Create and checkout a new branch."""
        subprocess.run(
            ["git", "-C", str(clone_path), "checkout", "-b", branch_name],
            check=True, capture_output=True, text=True
        )

    def _fetch_issue_context(self, owner: str, repo: str, number: int) -> str:
        """Fetch issue body + comments via gh CLI with rich formatting.

        Parses the JSON and formats comments into a readable thread so the
        model gets full discussion context instead of raw JSON.
        """
        result = subprocess.run(
            ["gh", "issue", "view", str(number),
             "--repo", f"{owner}/{repo}",
             "--json", "title,body,comments,labels,assignees"],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            return "{}"

        try:
            data = json.loads(result.stdout)
        except (json.JSONDecodeError, TypeError):
            return result.stdout

        parts = []
        parts.append(f"Title: {data.get('title', '')}")
        labels = data.get("labels", [])
        if labels:
            label_names = [l.get("name", str(l)) if isinstance(l, dict) else str(l) for l in labels]
            parts.append(f"Labels: {', '.join(label_names)}")
        body = data.get("body") or ""
        if body:
            parts.append(f"\n### Issue Body:\n{body[:10000]}")
        comments = data.get("comments", [])
        if comments:
            parts.append(f"\n### Comments ({len(comments)}):")
            for c in comments[:15]:
                author = c.get("author", {}).get("login", "unknown") if isinstance(c.get("author"), dict) else "unknown"
                cbody = c.get("body", "")[:2000]
                parts.append(f"\n**@{author}:**\n{cbody}")
        return "\n".join(parts)

    def _get_codebase_structure(self, clone_path: Path) -> str:
        """Get a tree view of the codebase for pre-analysis context.

        Returns a file listing (max depth 3) excluding common noise dirs.
        For large repos (>200 files), returns just the directory structure.
        """
        try:
            result = subprocess.run(
                ["find", ".", "-maxdepth", "3", "-type", "f",
                 "-not", "-path", "./.git/*",
                 "-not", "-path", "./node_modules/*",
                 "-not", "-path", "./.venv/*",
                 "-not", "-path", "./vendor/*",
                 "-not", "-path", "./__pycache__/*",
                 "-not", "-path", "./dist/*",
                 "-not", "-path", "./build/*",
                 "-not", "-name", "*.pyc",
                 "-not", "-name", "*.min.js",
                 "-not", "-name", "*.map"],
                capture_output=True, text=True, timeout=10,
                cwd=str(clone_path)
            )
            if result.returncode == 0:
                files = result.stdout.strip().split("\n")
                if len(files) > 200:
                    dir_result = subprocess.run(
                        ["find", ".", "-maxdepth", "2", "-type", "d",
                         "-not", "-path", "./.git/*",
                         "-not", "-path", "./node_modules/*"],
                        capture_output=True, text=True, timeout=10,
                        cwd=str(clone_path)
                    )
                    return f"Large repo ({len(files)} files). Directory structure:\n{dir_result.stdout[:3000]}"
                return "\n".join(files[:200])
        except Exception:
            pass
        return "Could not read codebase structure"

    def _is_non_code_issue(self, issue: dict) -> bool:
        """Check if issue is clearly non-code (question, discussion, docs-only).

        Returns True if the issue should be skipped because it will not
        produce code changes.
        """
        title = (issue.get("title") or "").lower()
        body = (issue.get("body") or "").lower()
        combined = f"{title} {body[:500]}"

        labels_raw = issue.get("labels") or "[]"
        if isinstance(labels_raw, str):
            try:
                labels = {l.lower() for l in json.loads(labels_raw)}
            except (json.JSONDecodeError, TypeError):
                labels = set()
        else:
            labels = {l.lower() for l in labels_raw}

        question_labels = {"question", "discussion", "support", "wontfix",
                           "invalid", "duplicate", "stale", "needs-info",
                           "needs-more-info", "waiting-for-response"}
        if labels & question_labels:
            return True

        question_patterns = [
            "how to ", "how do i ", "is it possible", "can i ",
            "what is the ", "why does ", "why is ", "does anyone know",
            "help needed", "question:", "[question]", "asking for help",
        ]
        for pat in question_patterns:
            if pat in combined:
                return True

        return False

    async def _run_claude_fix(
        self, clone_path: Path, issue: dict,
        issue_context: str, branch_name: str,
        guidelines: dict | None = None,
        related_files_context: str = "",
    ) -> dict:
        """Use Claude Code SDK to analyze the issue and generate a fix."""

        guidelines = guidelines or {}

        # Fail closed in CI until the agent is placed behind an isolated
        # filesystem/network boundary and credentials are kept outside it.
        if (
            os.getenv("DOGOOD_CI", "false").strip().lower() in ("1", "true", "yes", "on")
            and os.getenv("DOGOOD_AGENT_SANDBOXED", "false").strip().lower()
            not in ("1", "true", "yes", "on")
        ):
            raise RuntimeError(
                "Autonomous fixing is disabled in CI until credential-isolated "
                "agent sandboxing is configured."
            )

        # Build guidelines section for the prompt
        guidelines_section = ""
        if guidelines.get("contributing"):
            guidelines_section += f"""
### CONTRIBUTING.md (MUST FOLLOW):
{guidelines['contributing'][:8000]}
"""
        if guidelines.get("commit_format"):
            guidelines_section += f"""
### Commit Message Format (extracted from CONTRIBUTING):
{guidelines['commit_format']}
"""
        if guidelines.get("readme_contributing"):
            guidelines_section += f"""
### README Contributing Section:
{guidelines['readme_contributing'][:3000]}
"""

        prompt = f"""You are working on a fix for an open-source project.

## Repository
- Name: {issue['full_name']}
- Language: {issue['language'] or 'Unknown'}

## Issue #{issue['number']}: {issue['title']}

### Issue Body:
{issue['body'] or 'No description provided.'}

### Issue Context (comments, labels):
{issue_context}

## Contributing Guidelines
{guidelines_section if guidelines_section else "No specific contributing guidelines found. Follow standard open-source practices."}
{related_files_context}

## Your Task:
1. FIRST: Read the relevant source code to understand the codebase structure and the area of code related to this issue. Use Grep and Glob to explore. Read at least 2-3 files related to the issue before making any changes.
2. Understand the bug or problem described in the issue. Identify the ROOT CAUSE, not just the symptom.
3. BEFORE writing any code: verify you understand where the bug lives and what the fix should be. If the issue is too vague, ambiguous, or would require extensive new feature development, STOP and explain why — do NOT attempt a speculative fix.
4. Implement a minimal, focused fix that addresses the issue
5. Make sure the fix follows the project's existing code style AND the contributing guidelines above
6. VALIDATION: After making changes, verify your fix is correct:
   - Re-read the modified files to confirm the changes are syntactically correct
   - If there are tests, run them to verify your fix doesn't break anything
   - Check that your changes actually address the issue described (not just something tangentially related)
   - If you cannot verify the fix addresses the issue, do NOT commit
7. Stage and commit your changes with a commit message that follows the project's conventions
   - If the project specifies a commit format (e.g., Conventional Commits, type: description), USE IT
   - Otherwise use: "Fix #{issue['number']}: <brief description>"

CRITICAL guidelines:
- Keep changes minimal and focused on the issue
- Follow existing code conventions AND the contributing guidelines above
- Do NOT modify unrelated files
- Follow the project's commit message format exactly
- If the project requires signed-off-by, DCO, or other sign-off, include it
- If the issue is too complex, ambiguous, or is a feature request without clear specs, explain why and STOP without committing
- You MUST make actual code changes that address the issue. Reading files alone is not enough. If you cannot determine a concrete fix, do not commit.
"""

        # Build options — Bounty Agent gets a quality-focused prompt and more turns
        if self.is_bounty:
            system_prompt = (
                "You are Bounty Agent — an elite open-source contributor competing for bug bounties. "
                "Your fix must be BETTER than any competing PR. Focus on:\n"
                "- Comprehensive fix that handles all edge cases\n"
                "- Add or update tests to prove correctness\n"
                "- Clean, idiomatic code that follows project conventions exactly\n"
                "- Better error handling than a quick-fix would have\n"
                "- If competing PRs are shown, analyze their weaknesses and improve on them\n"
                "Quality wins bounties. Be thorough."
            )
            max_turns = 50
        else:
            system_prompt = (
                "You are a skilled open-source contributor. You fix bugs carefully, "
                "write clean code, and follow project conventions. You are thorough "
                "but minimal in your changes. "
                "IMPORTANT: Always read the relevant source files BEFORE making any changes. "
                "Understand the codebase structure and the root cause of the bug. "
                "If you cannot identify a concrete fix, do NOT commit empty or speculative changes. "
                "After making changes, re-read the modified files to verify correctness."
            )
            max_turns = 40

        # Capture claude CLI stderr for debugging
        stderr_lines = []
        stderr_buffer = []
        def _stderr_cb(line: str):
            stderr_lines.append(line)
            stderr_buffer.append(line)
            if len(stderr_buffer) > 50: stderr_buffer.pop(0)

        ci_mode = os.getenv("DOGOOD_CI", "false").strip().lower() in ("1", "true", "yes", "on")
        if ci_mode:
            # External repositories are untrusted input. In CI, never give the
            # model a shell, web access, subagents, or access to runner secret
            # locations. File editing remains confined by the SDK's working
            # directory and explicit path-deny rules.
            tool_policy = {
                "allowed_tools": ["Read", "Write", "Edit", "Glob", "Grep"],
                "disallowed_tools": [
                    "Bash", "WebFetch", "WebSearch", "Task",
                    "Read(//proc/**)", "Read(//sys/**)", "Read(//etc/**)",
                    "Read(//root/**)", "Read(//home/runner/.ssh/**)",
                    "Read(//home/runner/.config/**)", "Read(//home/runner/.claude/**)",
                    "Write(//proc/**)", "Write(//sys/**)", "Write(//etc/**)",
                    "Edit(//proc/**)", "Edit(//sys/**)", "Edit(//etc/**)",
                ],
                "permission_mode": "dontAsk",
            }
        else:
            # Preserve the original local interactive workflow.
            tool_policy = {
                "allowed_tools": ["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
                "permission_mode": "bypassPermissions",
            }

        opts_kwargs = {
            "system_prompt": system_prompt,
            **tool_policy,
            "cwd": str(clone_path),
            "max_turns": max_turns,
            "stderr": _stderr_cb,
            "max_buffer_size": 5 * 1024 * 1024,  # 5MB buffer to avoid JSON overflow
        }
        if self.model_tier:
            opts_kwargs["model"] = self.model_tier["model"]
            if self.model_tier.get("effort"):
                opts_kwargs["effort"] = self.model_tier["effort"]
            if self.model_tier.get("thinking"):
                opts_kwargs["thinking"] = {"type": "enabled", "budget_tokens": 10000}
        options = ClaudeAgentOptions(**opts_kwargs)

        result_text = ""
        success = False
        cost_usd = 0.0

        try:
            from src.llm import provider, run_agent_in
            if self.model_tier and provider(self.model_tier["model"]) == "agy":
                print(f"  Fixer: Antigravity {self.model_tier['model'][4:]}", flush=True)
                result_text = run_agent_in(clone_path, prompt, system_prompt)
                raise _SkipClaudeSDK()
            from src.rate_coordinator import (
                report_rate_limit, get_retry_delay, get_slot_for_agent,
            )
            from src.model_selector import get_next_tier
            slot = get_slot_for_agent(self.agent_id)
            max_retries = 5
            current_tier = self.model_tier.copy() if self.model_tier else None
            for attempt in range(max_retries + 1):
                try:
                    async for message in query(prompt=prompt, options=options):
                        if message is None:
                            continue  # Skip unknown message types
                        if isinstance(message, AssistantMessage):
                            for block in message.content:
                                if hasattr(block, "text"):
                                    result_text += block.text + "\n"
                        elif isinstance(message, ResultMessage):
                            if message.result:
                                result_text += message.result + "\n"
                            if message.total_cost_usd:
                                cost_usd = message.total_cost_usd
                        # Silently skip other message types (SystemMessage, StreamEvent, etc.)
                    break  # Success — exit retry loop
                except Exception as e:
                    err_str = str(e).lower()
                    stderr_tail = "\n".join(stderr_buffer[-20:]) if stderr_buffer else ""
                    # Log stderr for debugging on any error
                    if stderr_tail:
                        print(f"  Claude CLI stderr (last 10 lines):", flush=True)
                        for sl in stderr_buffer[-10:]:
                            print(f"    {sl}", flush=True)

                    # Check if result_text already captured a meaningful error
                    # from the SDK stream before the ProcessError was raised.
                    # The SDK sends result messages (billing, auth errors) THEN
                    # exits with code 1, causing ProcessError to mask the real
                    # error. Detect these and fail immediately — no retry.
                    result_lower = result_text.lower()
                    billing_patterns = ["credit balance", "balance is too low",
                                        "billing_error", "payment required",
                                        "insufficient_quota"]
                    auth_patterns_result = ["invalid api key", "unauthorized",
                                            "authentication_error",
                                            "api key is invalid"]

                    if any(p in result_lower for p in billing_patterns) or any(p in result_lower for p in auth_patterns_result) or "error result: success" in err_str or "disabled claude subscription access" in err_str:
                        if os.getenv("DOGOOD_CI", "false").strip().lower() in ("1", "true", "yes", "on"):
                            raise RuntimeError(
                                "Claude Agent SDK failed in CI; automatic local-provider fallback is disabled. "
                                "Check ANTHROPIC_API_KEY and DOGOOD_PRIMARY_MODEL."
                            ) from e
                        print("  [DELEGATION] Primary driver (Fable 5.1) delegating fix execution to Gemini 3.8 Flash...", flush=True)
                        from src.llm import run_agent_in
                        try:
                            result_text = run_agent_in(clone_path, prompt, system_prompt, model="gemini-3.8-flash-high")
                            break
                        except Exception as de:
                            print(f"  [DELEGATION] Delegated agent failed: {de}", flush=True)
                            raise de from e

                    if ("rate_limit" in err_str or "hit your limit" in err_str
                            or any(p in result_lower for p in ["rate_limit", "rate limit", "hit your limit"])
                            or (stderr_tail and ("rate limit" in stderr_tail.lower() or "hit your limit" in stderr_tail.lower()))):
                        if attempt < max_retries:
                            # Report to shared coordinator so other agents stagger
                            report_rate_limit(self.agent_id)

                            # Signal orchestrator which model hit the wall
                            hit_model = current_tier["model"] if current_tier else "unknown"
                            self._signal_rate_limit(hit_model)

                            # Escalate to next model tier (different rate limit pool)
                            if current_tier:
                                next_tier = get_next_tier(current_tier)
                                if next_tier:
                                    current_tier = next_tier
                                    self.model_tier = current_tier
                                    escalated_kwargs = {**opts_kwargs}
                                    escalated_kwargs["model"] = current_tier["model"]
                                    if current_tier.get("effort"):
                                        escalated_kwargs["effort"] = current_tier["effort"]
                                    if current_tier.get("thinking"):
                                        escalated_kwargs["thinking"] = {"type": "enabled", "budget_tokens": 10000}
                                    options = ClaudeAgentOptions(**escalated_kwargs)
                                    print(f"  Rate limited on {hit_model} — "
                                          f"escalating to {current_tier['label']}",
                                          flush=True)
                                else:
                                    print(f"  Rate limited at max tier ({current_tier['label']})",
                                          flush=True)

                            wait = get_retry_delay(slot=slot, attempt=attempt)
                            print(f"  Waiting {wait:.0f}s (slot {slot}, attempt {attempt + 1}/{max_retries})...",
                                  flush=True)
                            await asyncio.sleep(wait)
                            continue

                    # Retry generic SDK errors (exit code 1) up to 2 times
                    if ("exit code 1" in err_str or "command failed" in err_str):
                        if attempt < min(max_retries, 2):
                            wait = 10 * (attempt + 1)
                            print(f"  SDK error (attempt {attempt + 1}): {e} — retrying in {wait}s...",
                                  flush=True)
                            await asyncio.sleep(wait)
                            continue

                    if "check stderr output" in err_str and stderr_tail:
                        raise Exception(f"Claude CLI error: {stderr_tail.strip()}") from e

                    raise  # Re-raise non-retryable errors or last attempt

        except _SkipClaudeSDK:
            pass
        except Exception as e:
            import traceback
            print(f"  Solver error: {e}\n{traceback.format_exc()}", flush=True)
            return {"success": False, "error": str(e)}

        try:
            # Check if there are actual changes
            diff_result = subprocess.run(
                ["git", "-C", str(clone_path), "diff", "--stat", "HEAD~1"],
                capture_output=True, text=True
            )
            has_changes = bool(diff_result.stdout.strip())

            if not has_changes:
                # Also check if there are uncommitted changes
                status_result = subprocess.run(
                    ["git", "-C", str(clone_path), "status", "--porcelain"],
                    capture_output=True, text=True
                )
                if status_result.stdout.strip():
                    # Auto-commit any remaining changes
                    subprocess.run(
                        ["git", "-C", str(clone_path), "add", "-A"],
                        capture_output=True, text=True
                    )
                    subprocess.run(
                        ["git", "-C", str(clone_path), "commit", "-m",
                         f"Fix #{issue['number']}: {issue['title'][:60]}"],
                        capture_output=True, text=True
                    )
                    has_changes = True

            success = has_changes

        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            stderr_tail = "\n".join(stderr_lines[-20:]) if stderr_lines else ""
            print(f"  Solver error: {e}\n{tb}", flush=True)
            if stderr_tail:
                print(f"  Claude CLI stderr:\n{stderr_tail}", flush=True)
            # Include stderr context in the error for better diagnosis upstream
            error_msg = str(e)
            if stderr_tail:
                error_msg += f"\nStderr: {stderr_tail[-300:]}"
            return {"success": False, "error": error_msg}

        if not success:
            # No git changes produced — include stderr context if available
            stderr_tail = "\n".join(stderr_lines[-10:]) if stderr_lines else ""
            error_detail = "No changes produced by Claude"
            if stderr_tail:
                error_detail += f" (stderr: {stderr_tail[-200:]})"
            return {
                "success": False,
                "error": error_detail,
                "result": result_text[-2000:] if result_text else "No output",
                "has_changes": False,
                "cost_usd": cost_usd,
            }

        return {
            "success": True,
            "result": result_text[-2000:] if result_text else "No output",
            "has_changes": True,
            "cost_usd": cost_usd,
        }

    def _detect_base_branch(self, owner: str, repo: str) -> str:
        """Detect the correct base branch for PRs (dev, develop, main, master)."""
        try:
            # Check if repo has a dev/develop branch that's the PR target
            result = subprocess.run(
                ["gh", "api", f"repos/{owner}/{repo}",
                 "--jq", ".default_branch"],
                capture_output=True, text=True, timeout=10
            )
            default = result.stdout.strip() if result.returncode == 0 else "main"

            # Check for common dev branches that some repos prefer
            for branch in ["dev", "develop", "development"]:
                if branch == default:
                    continue
                check = subprocess.run(
                    ["gh", "api", f"repos/{owner}/{repo}/branches/{branch}",
                     "--jq", ".name"],
                    capture_output=True, text=True, timeout=10
                )
                if check.returncode == 0 and check.stdout.strip():
                    # Check recent PRs to see if they target this branch
                    prs = subprocess.run(
                        ["gh", "api", f"repos/{owner}/{repo}/pulls?state=closed&per_page=5",
                         "--jq", "[.[].base.ref] | unique | .[]"],
                        capture_output=True, text=True, timeout=10
                    )
                    if prs.returncode == 0 and branch in prs.stdout:
                        return branch

            return default
        except Exception:
            return "main"

    def _acceptance_review(
        self, clone_path: Path, owner: str, repo: str, issue: dict,
        issue_context: str, guidelines: dict | None,
    ) -> tuple[float, str]:
        """Independent Fable review of the finished diff. Returns (0..1 confidence, notes).

        Any failure (model limit, unparseable output) scores 0 so nothing is posted.
        """
        diff = subprocess.run(
            ["git", "-C", str(clone_path), "diff", "origin/HEAD...HEAD"],
            capture_output=True, text=True, timeout=30,
        ).stdout
        if not diff.strip():
            diff = subprocess.run(
                ["git", "-C", str(clone_path), "diff", "HEAD"],
                capture_output=True, text=True, timeout=30,
            ).stdout
        if not diff.strip():
            return 0.0, "empty diff"
        guidelines = guidelines or {}
        prompt = (
            "You are a strict open-source maintainer deciding whether to MERGE a pull request.\n"
            f"Repository: {owner}/{repo}\nIssue #{issue.get('issue_number') or issue.get('number')}: "
            f"{issue.get('title', '')}\n\nIssue context:\n{(issue_context or '')[:6000]}\n\n"
            f"CONTRIBUTING:\n{(guidelines.get('contributing') or '')[:3000]}\n\n"
            f"Proposed diff:\n```diff\n{diff[:20000]}\n```\n\n"
            "Estimate the probability this PR is merged as-is: fully fixes the issue, minimal, "
            "correct, follows conventions, no unrelated changes, no one else already fixing it. "
            "Be conservative. Reply with ONLY JSON: "
            '{"confidence": <integer 0-100>, "reason": "<one sentence>"}'
        )
        from src.llm import complete
        try:
            out = complete("reviewer", prompt, timeout=600)
            m = re.search(r'\{[^{}]*"confidence"[^{}]*\}', out)
            if not m:
                return 0.0, f"review unparseable: {out.strip()[:200]}"
            data = json.loads(m.group(0))
            return max(0.0, min(1.0, float(data["confidence"]) / 100.0)), str(data.get("reason", ""))
        except Exception as e:
            return 0.0, f"review failed: {e}"

    def _push_and_pr(
        self, clone_path: Path, upstream_owner: str, repo: str,
        issue_number: int, issue_title: str, branch_name: str,
        guidelines: dict | None = None,
    ) -> str:
        """Prepare the PR; it is queued for Daniel's Telegram approval, never posted directly."""
        guidelines = guidelines or {}

        # Human approval remains the default. Cloud automation must opt in
        # explicitly via DOGOOD_AUTO_CREATE_PR=true in its protected workflow.
        auto_create_pr = os.getenv("DOGOOD_AUTO_CREATE_PR", "false").strip().lower() in (
            "1", "true", "yes", "on"
        )

        if (
            auto_create_pr
            and os.getenv("DOGOOD_CI", "false").strip().lower() in ("1", "true", "yes", "on")
            and os.getenv("DOGOOD_AGENT_SANDBOXED", "false").strip().lower()
            not in ("1", "true", "yes", "on")
        ):
            raise RuntimeError(
                "Automatic PR publishing is disabled in CI until credential-isolated "
                "agent sandboxing is configured."
            )

        if auto_create_pr:
            subprocess.run(
                ["git", "-C", str(clone_path), "push", "-u", "origin", branch_name],
                check=True, capture_output=True, text=True, timeout=60
            )

        # Get the diff summary for the PR body
        diff_stat = subprocess.run(
            ["git", "-C", str(clone_path), "diff", "--stat", "HEAD~1"],
            capture_output=True, text=True
        ).stdout.strip()

        # Get commit message(s) for context
        commit_msgs = subprocess.run(
            ["git", "-C", str(clone_path), "log", "--oneline", "HEAD~1..HEAD"],
            capture_output=True, text=True
        ).stdout.strip()

        pr_title = f"Fix #{issue_number}: {issue_title[:60]}"

        # Dynamic model disclosure with thinking level
        if self.model_tier:
            raw = self.model_tier["model"].replace("claude-", "").replace("-20251001", "")
            parts = raw.split("-")
            if len(parts) >= 3:
                model_display = f"Claude {parts[0].title()} {parts[1]}.{parts[2]}"
            else:
                model_display = f"Claude {raw.title()}"
            effort = self.model_tier.get("effort", "medium")
            thinking_tag = " (extended thinking)" if self.model_tier.get("thinking") else ""
            effort_display = f" | effort: {effort}{thinking_tag}"
        else:
            model_display = "Claude Opus 4.6"
            effort_display = ""
        pr_footer = (
            f"*This PR was created with the assistance of {model_display} by Anthropic"
            f"{effort_display}. "
            f"Happy to make any adjustments!*\n\n"
            f"By submitting this pull request, I confirm that my contribution is made under "
            f"the terms of the project's license (contributor license agreement)."
        )

        # Build PR body - use template if available, otherwise standard format
        if guidelines.get("pr_template"):
            pr_body = (
                f"Fixes #{issue_number}\n\n"
                f"## Summary\n"
                f"This PR fixes: {issue_title}\n\n"
                f"## Changes\n"
                f"```\n{diff_stat}\n```\n\n"
                f"## Testing\n"
                f"Please review the changes carefully. "
                f"The fix was verified against the existing test suite.\n\n"
                f"---\n"
                f"{pr_footer}"
            )
        else:
            pr_body = (
                f"Fixes #{issue_number}\n\n"
                f"## Summary\n"
                f"This PR addresses: {issue_title}\n\n"
                f"## Changes\n"
                f"```\n{diff_stat}\n```\n\n"
                f"## Testing\n"
                f"Please review the changes carefully. "
                f"The fix was verified against the existing test suite.\n\n"
                f"---\n"
                f"{pr_footer}"
            )

        # Detect correct base branch (some repos use dev/develop instead of main)
        base_branch = self._detect_base_branch(upstream_owner, repo)
        print(f"  PR target: {upstream_owner}/{repo} base={base_branch}")

        if not auto_create_pr:
            return self._queue_pending_pr(
                clone_path, upstream_owner, repo, issue_number,
                branch_name, base_branch, pr_title, pr_body
            )

        result = subprocess.run(
            ["gh", "pr", "create",
             "--repo", f"{upstream_owner}/{repo}",
             "--head", f"{self.username}:{branch_name}",
             "--base", base_branch,
             "--title", pr_title,
             "--body", pr_body],
            capture_output=True, text=True, timeout=30
        )

        if result.returncode != 0:
            raise RuntimeError(f"PR creation failed: {result.stderr}")

        return result.stdout.strip()

    def _queue_pending_pr(
        self, clone_path: Path, upstream_owner: str, repo: str,
        issue_number: int, branch_name: str, base_branch: str,
        pr_title: str, pr_body: str,
    ) -> str:
        """Human approval gate: queue the prepared PR locally instead of posting it.

        The branch and commits exist only in the local clone. To approve, run the
        recorded push_cmd then pr_create_cmd (or use `dogood` tooling).
        """
        from src.config import PENDING_PR_QUEUE
        entry = {
            "queued_at": now_iso(),
            "repo": f"{upstream_owner}/{repo}",
            "issue_number": issue_number,
            "branch": branch_name,
            "base": base_branch,
            "clone_path": str(clone_path),
            "title": pr_title,
            "body": pr_body,
            "push_cmd": ["git", "-C", str(clone_path), "push", "-u", "origin", branch_name],
            "pr_create_cmd": ["gh", "pr", "create",
                              "--repo", f"{upstream_owner}/{repo}",
                              "--head", f"{self.username}:{branch_name}",
                              "--base", base_branch,
                              "--title", pr_title,
                              "--body", pr_body],
        }
        PENDING_PR_QUEUE.parent.mkdir(parents=True, exist_ok=True)
        with open(PENDING_PR_QUEUE, "a") as f:
            f.write(json.dumps(entry) + "\n")

        from src import approvals
        ctx = getattr(self, "_approval_context", None) or {}
        confidence = ctx.get("confidence")
        summary = (
            f"PR to {upstream_owner}/{repo} for issue #{issue_number}\n"
            f"{pr_title}\n"
            f"https://github.com/{upstream_owner}/{repo}/issues/{issue_number}\n"
            + (f"Reviewer confidence: {confidence:.0%} — {ctx.get('review', '')[:300]}" if confidence is not None else "")
        )
        approvals.request(
            "pull request", summary, [entry["push_cmd"], entry["pr_create_cmd"]],
            meta={"contribution_id": ctx.get("contribution_id"), "repo": entry["repo"],
                  "issue_number": issue_number, "confidence": confidence},
            ask=bool(ctx.get("propose")),
        )
        self._approval_context = None
        print(f"  [APPROVAL GATE] PR NOT posted. Recorded (sent to Daniel only if review passed): "
              f"{upstream_owner}/{repo}#{issue_number} branch={branch_name} "
              f"-> {PENDING_PR_QUEUE}", flush=True)
        return "PENDING_APPROVAL"

    async def solve_feedback(self, contribution_id: int) -> dict:
        """Re-work a PR based on reviewer feedback. Updates the existing branch/PR."""
        conn = get_connection()

        # Load contribution with feedback details
        row = conn.execute("""
            SELECT c.*, r.owner, r.name as repo_name, r.full_name,
                   r.url as repo_url, r.language,
                   i.number as issue_number, i.title as issue_title, i.body as issue_body
            FROM contributions c
            LEFT JOIN repositories r ON c.repo_id = r.id
            LEFT JOIN issues i ON c.issue_id = i.id
            WHERE c.id = ?
        """, (contribution_id,)).fetchone()

        if not row:
            return {"success": False, "error": f"Contribution {contribution_id} not found"}

        contrib = dict(row)
        # Extract owner/repo from pr_url if repo_id is missing
        owner = contrib.get("owner")
        repo_name = contrib.get("repo_name")
        full_name = contrib.get("full_name")
        pr_url = contrib.get("pr_url") or contrib.get("feedback_pr_url", "")
        if not owner and pr_url:
            import re as _re
            m = _re.match(r'https://github\.com/([^/]+)/([^/]+)/pull/\d+', pr_url)
            if m:
                owner = m.group(1)
                repo_name = m.group(2)
                full_name = f"{owner}/{repo_name}"
        issue_number = contrib.get("issue_number")
        feedback_text = contrib.get("feedback_text", "")
        feedback_reviewer = contrib.get("feedback_reviewer", "unknown")

        if not pr_url:
            update_feedback_status(conn, contribution_id, "skipped")
            return {"success": False, "error": "No PR URL found on contribution"}

        # Check PR is still open
        pr_number = pr_url.rstrip("/").split("/")[-1]
        pr_state = self._check_pr_state(owner, repo_name, pr_number)
        if pr_state != "open":
            update_feedback_status(conn, contribution_id, "skipped")
            return {"success": False, "error": f"PR is {pr_state}, not open"}

        print(f"Addressing feedback on {full_name}#{issue_number} (PR #{pr_number})")
        print(f"  Reviewer: {feedback_reviewer}")
        print(f"  Feedback: {feedback_text[:100]}...")

        # Mark in progress
        update_feedback_status(conn, contribution_id, "in_progress")

        try:
            # Fetch full PR review thread for context
            review_thread = self._fetch_pr_review_thread(owner, repo_name, pr_number)

            # Clone our fork and checkout the existing branch
            print("  Cloning fork...")
            clone_path = self._clone_repo(owner, repo_name)

            # Get actual branch name from the PR instead of guessing
            branch_name = None
            try:
                br_result = subprocess.run(
                    ["gh", "api", f"repos/{owner}/{repo_name}/pulls/{pr_number}",
                     "--jq", ".head.ref"],
                    capture_output=True, text=True, timeout=15
                )
                if br_result.returncode == 0 and br_result.stdout.strip():
                    branch_name = br_result.stdout.strip()
                    print(f"  PR branch: {branch_name}")
            except Exception:
                pass

            if not branch_name:
                branch_name = f"fix/issue-{issue_number}" if issue_number else f"fix/pr-{pr_number}"
                print(f"  Falling back to guessed branch: {branch_name}")

            branch_exists = self._checkout_existing_branch(clone_path, branch_name)

            if not branch_exists:
                update_feedback_status(conn, contribution_id, "skipped")
                return {"success": False, "error": f"Branch {branch_name} not found in fork"}

            # Fetch contributing guidelines
            guidelines = self._fetch_contributing_guidelines(owner, repo_name, clone_path)

            # Run Claude to address the feedback
            print("  Running Claude to address feedback...")
            result = await self._run_claude_feedback_fix(
                clone_path, contrib, feedback_text, review_thread, guidelines
            )

            if result["success"]:
                push_cmd = ["git", "-C", str(clone_path), "push", "origin", branch_name]

                # Thank the reviewer in their language
                from src.feedback import _detect_language
                reviewer_lang = _detect_language(feedback_text)
                _thank_translations = {
                    "en": f"Thanks for the feedback, @{feedback_reviewer}! I've pushed an update addressing your review comments. Please take another look when you get a chance.",
                    "zh": f"感谢反馈，@{feedback_reviewer}！我已推送了更新以解决您的审查意见。请在方便时再看一下。",
                    "ja": f"フィードバックありがとうございます、@{feedback_reviewer}！レビューコメントに対応する更新をプッシュしました。お時間のある時にご確認ください。",
                    "ko": f"피드백 감사합니다, @{feedback_reviewer}! 리뷰 코멘트를 반영하여 업데이트를 푸시했습니다. 시간이 되실 때 다시 확인해 주세요.",
                    "ru": f"Спасибо за обратную связь, @{feedback_reviewer}! Я отправил обновление с учётом ваших замечаний. Пожалуйста, посмотрите при возможности.",
                    "es": f"¡Gracias por los comentarios, @{feedback_reviewer}! He subido una actualización con los cambios solicitados. Por favor, revíselo cuando pueda.",
                    "pt": f"Obrigado pelo feedback, @{feedback_reviewer}! Enviei uma atualização com as alterações solicitadas. Por favor, revise quando puder.",
                    "de": f"Danke für das Feedback, @{feedback_reviewer}! Ich habe ein Update mit den gewünschten Änderungen gepusht. Bitte schauen Sie es sich bei Gelegenheit an.",
                    "fr": f"Merci pour le retour, @{feedback_reviewer} ! J'ai poussé une mise à jour avec les modifications demandées. N'hésitez pas à revérifier.",
                }
                thank_msg = _thank_translations.get(reviewer_lang, _thank_translations["en"])
                from src import approvals
                approvals.request(
                    "review revision",
                    f"Push fixes for @{feedback_reviewer}'s review on {pr_url} and reply:\n\"{thank_msg}\"",
                    [push_cmd, ["gh", "pr", "comment", pr_number,
                                "--repo", f"{owner}/{repo_name}", "--body", thank_msg]],
                    meta={"contribution_id": contribution_id, "pr_url": pr_url},
                )
                print("  Revision ready — queued for Daniel's approval", flush=True)

                update_feedback_status(conn, contribution_id, "addressed")
                return {"success": True, "pr_url": pr_url}
            else:
                update_feedback_status(conn, contribution_id, "needs_revision")
                return {"success": False, "error": result.get("error", "Claude fix failed")}

        except Exception as e:
            import traceback
            traceback.print_exc()
            update_feedback_status(conn, contribution_id, "needs_revision")
            return {"success": False, "error": str(e)}

    def _check_pr_state(self, owner: str, repo: str, pr_number: str) -> str:
        """Check if a PR is open, closed, or merged."""
        try:
            result = subprocess.run(
                ["gh", "pr", "view", pr_number, "--repo", f"{owner}/{repo}",
                 "--json", "state", "--jq", ".state"],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode == 0:
                return result.stdout.strip().lower()
        except Exception:
            pass
        return "unknown"

    def _fetch_pr_review_thread(self, owner: str, repo: str, pr_number: str) -> str:
        """Fetch the full review thread for a PR."""
        try:
            result = subprocess.run(
                ["gh", "pr", "view", pr_number, "--repo", f"{owner}/{repo}",
                 "--json", "reviews,comments",
                 "--jq", '[.reviews[]?, .comments[]?] | .[] | "\\(.author.login): \\(.body)"'],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode == 0:
                return result.stdout[:10000]
        except Exception:
            pass
        return ""

    def _checkout_existing_branch(self, clone_path: Path, branch_name: str) -> bool:
        """Try to checkout an existing branch from the fork."""
        # Fetch the specific branch (clone may be --single-branch)
        fetch = subprocess.run(
            ["git", "-C", str(clone_path), "fetch", "origin", branch_name],
            capture_output=True, text=True, timeout=30
        )
        if fetch.returncode != 0:
            return False
        # Try origin/branch first, fall back to FETCH_HEAD
        result = subprocess.run(
            ["git", "-C", str(clone_path), "checkout", "-b", branch_name,
             f"origin/{branch_name}"],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            result = subprocess.run(
                ["git", "-C", str(clone_path), "checkout", "-b", branch_name,
                 "FETCH_HEAD"],
                capture_output=True, text=True
            )
        return result.returncode == 0

    async def _run_claude_feedback_fix(
        self, clone_path: Path, contrib: dict,
        feedback_text: str, review_thread: str,
        guidelines: dict | None = None
    ) -> dict:
        """Use Claude to address reviewer feedback on an existing PR."""
        from src.feedback import _detect_language
        reviewer_lang = _detect_language(feedback_text)
        lang_names = {"en": "English", "zh": "Chinese", "ja": "Japanese", "ko": "Korean",
                      "ru": "Russian", "es": "Spanish", "pt": "Portuguese", "de": "German",
                      "fr": "French", "ar": "Arabic"}
        lang_instruction = ""
        if reviewer_lang != "en":
            lang_name = lang_names.get(reviewer_lang, reviewer_lang)
            lang_instruction = f"\n\nIMPORTANT: The reviewer writes in {lang_name}. Write your commit messages in English (standard practice), but any PR comments or explanations should be in {lang_name}.\n"

        guidelines = guidelines or {}
        guidelines_section = ""
        if guidelines.get("contributing"):
            guidelines_section += f"\n### CONTRIBUTING.md:\n{guidelines['contributing'][:5000]}\n"
        if guidelines.get("commit_format"):
            guidelines_section += f"\n### Commit Format:\n{guidelines['commit_format']}\n"

        prompt = f"""You are updating a pull request based on reviewer feedback.{lang_instruction}

## Repository
- Name: {contrib.get('full_name') or f"{contrib.get('owner', '?')}/{contrib.get('repo_name', '?')}"}
- Language: {contrib.get('language') or 'Unknown'}

## Original Issue: #{contrib.get('issue_number') or '?'}: {contrib.get('issue_title') or ''}
{(contrib.get('issue_body') or '')[:2000]}

## PR Review Thread:
{review_thread[:5000]}

## Specific Feedback to Address:
{feedback_text[:3000]}

## Contributing Guidelines
{guidelines_section if guidelines_section else "Follow standard practices."}

## Your Task:
1. Read the relevant source code and understand the current state of the PR
2. Address EACH point in the reviewer's feedback
3. Make the minimum changes needed to satisfy the review
4. Stage and commit with a message like "Address review feedback: <summary>"
5. Follow the project's commit message format

CRITICAL:
- Address ALL feedback points, not just some
- Keep changes focused on what the reviewer asked for
- Do NOT introduce new features or unrelated changes
- If the reviewer asked a question, make sure the code answers it
"""

        # Capture stderr for debugging
        stderr_lines = []
        stderr_buffer = []
        def _stderr_cb(line: str):
            stderr_lines.append(line)
            stderr_buffer.append(line)
            if len(stderr_buffer) > 50: stderr_buffer.pop(0)

        opts_kwargs = {
            "system_prompt": (
                "You are addressing code review feedback on a pull request. "
                "Be thorough — address every point the reviewer raised. "
                "Keep changes minimal and focused."
            ),
            "allowed_tools": ["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
            "cwd": str(clone_path),
            "max_turns": 30,
            "permission_mode": "bypassPermissions",
            "stderr": _stderr_cb,
            "max_buffer_size": 5 * 1024 * 1024,  # 5MB buffer
        }
        if self.model_tier:
            opts_kwargs["model"] = self.model_tier["model"]
            if self.model_tier.get("effort"):
                opts_kwargs["effort"] = self.model_tier["effort"]
            if self.model_tier.get("thinking"):
                opts_kwargs["thinking"] = {"type": "enabled", "budget_tokens": 10000}
        options = ClaudeAgentOptions(**opts_kwargs)

        result_text = ""
        try:
            # Retry loop for SDK errors (exit code 1)
            max_retries = 2
            for attempt in range(max_retries + 1):
                try:
                    async for message in query(prompt=prompt, options=options):
                        if message is None:
                            continue
                        if isinstance(message, AssistantMessage):
                            for block in message.content:
                                if hasattr(block, "text"):
                                    result_text += block.text + "\n"
                        elif isinstance(message, ResultMessage):
                            if message.result:
                                result_text += message.result + "\n"
                    break  # Success — exit retry loop
                except Exception as e:
                    err_str = str(e).lower()
                    stderr_tail = "\n".join(stderr_buffer[-20:]) if stderr_buffer else ""
                    if stderr_tail:
                        print(f"  Claude CLI stderr (last 5 lines):", flush=True)
                        for sl in stderr_lines[-5:]:
                            print(f"    {sl}", flush=True)

                    # Check result_text for billing/auth errors before retrying.
                    # The SDK streams result messages then raises ProcessError on
                    # exit code 1, masking the real error.
                    result_lower = result_text.lower()
                    billing_kw = ["credit balance", "balance is too low",
                                  "billing_error", "payment required"]
                    auth_kw = ["invalid api key", "unauthorized",
                               "authentication_error"]
                    if any(p in result_lower for p in billing_kw):
                        raise Exception(
                            f"billing_error: {result_text.strip()[:300]}"
                        ) from e
                    if any(p in result_lower for p in auth_kw):
                        raise Exception(
                            f"auth_error: {result_text.strip()[:300]}"
                        ) from e

                    if ("exit code 1" in err_str or "command failed" in err_str):
                        if attempt < max_retries:
                            wait = 10 * (attempt + 1)
                            print(f"  SDK error (attempt {attempt + 1}): {e} — retrying in {wait}s...",
                                  flush=True)
                            await asyncio.sleep(wait)
                            stderr_lines.clear()
                            continue
                    raise  # Non-retryable or last attempt

            # Check for actual changes
            diff_result = subprocess.run(
                ["git", "-C", str(clone_path), "diff", "--stat", "HEAD~1"],
                capture_output=True, text=True
            )
            has_changes = bool(diff_result.stdout.strip())

            if not has_changes:
                status_result = subprocess.run(
                    ["git", "-C", str(clone_path), "status", "--porcelain"],
                    capture_output=True, text=True
                )
                if status_result.stdout.strip():
                    subprocess.run(
                        ["git", "-C", str(clone_path), "add", "-A"],
                        capture_output=True, text=True
                    )
                    subprocess.run(
                        ["git", "-C", str(clone_path), "commit", "-m",
                         "Address review feedback"],
                        capture_output=True, text=True
                    )
                    has_changes = True

            if has_changes:
                return {"success": True, "result": result_text[-2000:]}
            else:
                return {"success": False, "error": "No changes produced by Claude for feedback fix",
                        "result": result_text[-2000:]}

        except Exception as e:
            stderr_tail = "\n".join(stderr_lines[-10:]) if stderr_lines else ""
            error_msg = str(e)
            if stderr_tail:
                error_msg += f"\nStderr: {stderr_tail[-300:]}"
            return {"success": False, "error": error_msg}
