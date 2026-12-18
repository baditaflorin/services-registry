#!/usr/bin/env python3
"""
Topic-driven registry generator.

Queries the GitHub API for every repo under baditaflorin/* with a
mesh-{0exec,0crawl,0docker,pages,custom} topic, then derives a services.json
entry per repo from the topics + repo metadata. Replaces the old
three-source merge in bin/build.py — no more snapshotting hub-app.js or
0crawl-services.json.

Per-service human-curated fields (description, example_path, public demo
token overrides) live in overrides.json, which IS hand-edited. Anything
not overridden falls back to GitHub's description / a sane default
example for the category.

Run:
    python3 bin/generate.py             # writes services.json + summary
    python3 bin/generate.py --dry-run   # prints diff without writing
    python3 bin/generate.py --only <id> # updates one entry and regenerates slices
    python3 bin/generate.py --only a,b  # the same for several entries, from one build
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVICES_JSON        = ROOT / "services.json"
SERVICES_PUBLIC_JSON = ROOT / "services-public.json"
PRIVATE_SERVICES_JSON = ROOT / "private-services.json"
CLUSTERS_JSON        = ROOT / "clusters.json"
OVERRIDES_JSON       = ROOT / "overrides.json"
SLUG_JSON            = ROOT / "slug.json"
RENAMES_JSON         = ROOT / "renames.json"
SUMMARY_TXT          = ROOT / "services.summary.txt"
CI_RESOURCES_JSON    = ROOT / "ci-resources.json"

# ─── G3: sanitized public mirror ───────────────────────────────────────
#
# `services-public.json` is a sanitized projection of `services.json` for
# untrusted external consumers (catalog UI, third-party readers, future
# cross-fleet federation). Same top-level shape as services.json (a list
# of entry dicts) so it's a drop-in replacement for tools that only need
# the public surface — they swap the URL suffix, nothing else changes.
#
# Policy: allowlist-only. Any field NOT in PUBLIC_FIELDS is dropped.
# Fail-closed on disclosure: a new field added to services.json defaults
# to "not exposed" until someone explicitly adds it to PUBLIC_FIELDS.
# This way schema growth never silently widens the public surface.
#
# Specifically dropped from the public mirror (and why):
#   host_port, container_port, port       — internal port allocation; an
#                                           attacker mapping the host is
#                                           not a public benefit
#   cert_domain                           — gateway cert-directory naming
#                                           detail; leaks SAN-bundle
#                                           grouping
#   proxy_egress                          — internal egress-routing flag
#                                           (Webshare residential proxy);
#                                           security-relevant op detail
#   internal_direct                        — reviewed private consumer route;
#                                           authorization capability
#   ui_cookie_bridge                      — nginx-render knob; internal
#   network_exposure                      — which of the 5 exposure states
#                                           (loopback/lan-internal/gateway-
#                                           ip-allowlisted/-authenticated/
#                                           -public) a service is in is
#                                           itself an attack signal, same
#                                           reasoning as the old `scope`
#                                           field it replaced
#   extra_server_names                    — gateway-side aliasing; an
#                                           internal nginx vhost knob
#   vhost                                 — render-time vhost knobs
#                                           (proxy_buffering, etc.)
#   static_fallback_key,                  — gateway template knobs
#   rewrite_token_path
#   depends_on                            — internal coupling map; useful
#                                           for fleet-graph audits, not
#                                           for external consumers
#   trl_evidence                          — multi-line internal review
#                                           commentary citing ADR paths,
#                                           session ids, internal infra
#   auth.public_demo_token                — even labeled "intentionally
#                                           public" demo tokens are
#                                           dropped fail-closed; if any
#                                           future entry actually wants
#                                           to advertise one, lift this
#                                           after operator review
PUBLIC_FIELDS: frozenset[str] = frozenset({
    "id", "name", "description", "category",
    "mesh", "kind", "language", "runtime",
    "tags",
    "url", "health_url", "repo_url",
    "example_path",
    "auth", "auth_help",
    "pages_url", "pages_source_branch",
    "trl", "trl_ceiling", "trl_ceiling_reason",
    "trl_assessed_at", "trl_assessor",
    "lifecycle",
    # placement (ADR-0039) -- scheduling metadata (pinned vs replicable),
    # not a disclosure risk, same reasoning as trl.
    "placement",
    # Rename records — old hostnames are already in public DNS as 301
    # redirect targets, so exposing the alias map is informational not
    # disclosure. Lets external bookmark-followers resolve old slugs.
    "aliases", "alias_urls", "rename_status", "rename_retire_at",
    # Exact public hostnames accepted as the service's runtime-graph target.
    # These identify an observed destination; they do not render or change
    # gateway routing.
    "graph_target_hosts",
    # access_tier — the opposite of a disclosure risk: this is the field
    # that tells a prospective caller (human or agent) which tier they'd
    # need before a gated tool call will succeed. Withholding it wouldn't
    # protect anything the mcp_ready/keystore gates don't already protect
    # — it would just make the catalog lie about what's actually required.
    "access_tier",
})

# Only service-key headers are part of the public auth contract. URL query and
# path-token credentials are no longer supported.
PUBLIC_AUTH_FIELDS: frozenset[str] = frozenset({
    "type", "header",
})

# Private services remain in the full operational registry only so
# fleet-runner can resolve their opaque ID, ports, visibility, and explicit
# cluster placement. They are never a catalog/discovery surface. Keep this
# contract deliberately small: actual network topology, certificate material,
# credential mechanisms, source URLs, and health URLs live in privileged
# Builder/IaC state, not here.
PRIVATE_SERVICE_REQUIRED_FIELDS: frozenset[str] = frozenset({
    "id", "name", "description", "category", "kind", "language",
    "runtime", "visibility", "cluster", "deployment_mode", "host_port",
    "container_port",
})
PRIVATE_SERVICE_ALLOWED_FIELDS: frozenset[str] = PRIVATE_SERVICE_REQUIRED_FIELDS
PRIVATE_SERVICE_FORBIDDEN_FIELDS: frozenset[str] = frozenset({
    "url", "health_url", "repo_url", "auth", "auth_help", "example_path",
    "example_path_source", "params",
    "pages_url", "pages_source_branch", "cert_domain", "alias_urls",
    "graph_target_hosts",
    "extra_server_names", "vhost", "network_exposure",
})


def validate_private_service_entry(entry: dict) -> None:
    """Reject private-service metadata that would create a catalog or
    topology disclosure.

    This mirrors schema/private-services.v1.json at the generator boundary,
    where CI already validates every source record without installing a JSON
    Schema dependency. Private services are intentionally independent of the
    topic-derived public catalog and must match its reviewed cluster/runtime.
    """
    if not isinstance(entry, dict):
        sys.exit("ERROR: private service entry must be an object")
    fields = set(entry)
    missing = PRIVATE_SERVICE_REQUIRED_FIELDS - fields
    if missing:
        sys.exit(f"ERROR: private service is missing required fields: {sorted(missing)}")
    forbidden = fields & PRIVATE_SERVICE_FORBIDDEN_FIELDS
    if forbidden:
        sys.exit(f"ERROR: private service contains forbidden catalog/topology fields: {sorted(forbidden)}")
    unknown = fields - PRIVATE_SERVICE_ALLOWED_FIELDS
    if unknown:
        sys.exit(f"ERROR: private service has unsupported fields: {sorted(unknown)}")
    if not isinstance(entry["id"], str) or not re.fullmatch(r"[a-z][a-z0-9-]*", entry["id"]):
        sys.exit("ERROR: private service id must be a stable kebab-case slug")
    for field in ("name", "description", "category", "kind", "language", "runtime"):
        if not isinstance(entry[field], str) or not entry[field].strip():
            sys.exit(f"ERROR: private service {field} must be a non-empty string")
    if entry["visibility"] != "private":
        sys.exit("ERROR: private service visibility must be 'private'")
    # The 0own Capsule is a systemd-managed Docker instance, with no public
    # endpoint. Keep this exception tied to its exact identity and placement.
    capsule = entry["id"] == "fleet-capsule"
    if entry["cluster"] != ("0own" if capsule else "0mcp"):
        sys.exit("ERROR: private service cluster does not match its approved placement")
    if entry["deployment_mode"] != "iac-rendered":
        sys.exit(
            "ERROR: private service deployment_mode must explicitly be "
            "'iac-rendered' so generic fleet-runner compose deployment is blocked"
        )
    if entry["kind"] != "container" or entry["runtime"] != ("systemd" if capsule else "compose"):
        sys.exit("ERROR: private service must use its reviewed container/runtime deployment shape")
    if capsule and (entry["language"] != "go" or entry["host_port"] != 18100 or entry["container_port"] != 18339):
        sys.exit("ERROR: fleet-capsule must use its reviewed language and private ports")
    if entry["language"] not in LANG_VALUES:
        sys.exit(f"ERROR: private service language must be one of {sorted(LANG_VALUES)}")
    for field in ("host_port", "container_port"):
        value = entry[field]
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
            sys.exit(f"ERROR: private service {field} must be an integer in 1..65535")


def load_private_services(path: Path = PRIVATE_SERVICES_JSON) -> list[dict]:
    """Load the small opaque private-service set.

    The file itself contains no private endpoint or credential material; it
    only prevents the runner from treating a reviewed private service as a
    public catalog entry or silently defaulting it to another cluster.
    """
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        sys.exit(f"ERROR: {path} is not valid JSON: {exc}")
    if not isinstance(raw, list):
        sys.exit(f"ERROR: {path} must be a JSON array")
    seen: set[str] = set()
    out: list[dict] = []
    for entry in raw:
        validate_private_service_entry(entry)
        if entry["id"] in seen:
            sys.exit(f"ERROR: duplicate private service id {entry['id']!r}")
        seen.add(entry["id"])
        out.append(dict(entry))
    return out


def validate_private_cluster_placements(entries: list[dict], path: Path = CLUSTERS_JSON) -> None:
    """Require the runner's canonical placement map to agree with each
    private row without allowing transport topology into the registry."""
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        sys.exit(f"ERROR: {path} is required for private service placement")
    except json.JSONDecodeError as exc:
        sys.exit(f"ERROR: {path} is not valid JSON: {exc}")
    if not isinstance(raw, dict) or set(raw) != {"placement"}:
        sys.exit(f"ERROR: {path} may contain only the placement map")
    placement = raw["placement"]
    if not isinstance(placement, dict):
        sys.exit(f"ERROR: {path} placement must be an object")
    for entry in entries:
        if placement.get(entry["id"]) != entry["cluster"]:
            sys.exit(
                f"ERROR: private service {entry['id']!r} requires explicit "
                f"placement {entry['cluster']!r} in {path}"
            )


def catalog_entries(entries: list[dict]) -> list[dict]:
    """Return only entries allowed in catalog-facing outputs.

    Keep this gate shared by every projection writer so a future slice cannot
    accidentally become a discovery route for a private service.
    """
    return [entry for entry in entries if entry.get("visibility") != "private"]


def to_public_entry(entry: dict) -> dict:
    """Sanitize one full registry entry into its public projection.

    Allowlist-only: keys not in PUBLIC_FIELDS are dropped. The `auth`
    sub-object is filtered separately by PUBLIC_AUTH_FIELDS so internal
    keystore-side knobs (or future hand-curated demo tokens) don't leak
    through the nested object. Output ordering matches PUBLIC_FIELDS
    insertion order isn't relied on — `write_public_mirror` sorts keys
    on serialization for deterministic diffs.
    """
    out: dict = {}
    for k, v in entry.items():
        if k not in PUBLIC_FIELDS:
            continue
        if k == "auth" and isinstance(v, dict):
            out[k] = {ak: av for ak, av in v.items() if ak in PUBLIC_AUTH_FIELDS}
        else:
            out[k] = v
    return out


def write_public_mirror(entries: list[dict]) -> tuple[int, int]:
    """Emit services-public.json: sanitized list, 2-space indent, sorted
    keys for diff-stability. Returns (entry_count, byte_size) for the
    main() summary line."""
    sanitized = [to_public_entry(e) for e in catalog_entries(entries)]
    blob = json.dumps(sanitized, indent=2, sort_keys=True) + "\n"
    SERVICES_PUBLIC_JSON.write_text(blob)
    return len(sanitized), len(blob)


# Sliced projections of services.json — sibling files emitted next to the
# full registry so AI consumers (and dashboards) can fetch just the fields
# they need instead of paying for the ~280 KB full blob. Each slice is a
# stable URL at raw.githubusercontent.com/baditaflorin/services-registry/main/<file>.
# Slices are derived (never hand-edited); rebuild via `bin/generate.py` or
# `bin/generate.py --slices-only`.
#
# Adding a new slice: add one entry below — value is either a callable
# (entry -> any) for non-dict shapes like the bare-id list, or a list of
# keys for the common "pick these fields, drop entries missing all of them"
# case. Slices are written compact (no indent) — they exist to minimize
# transferred bytes / tokens; the human-readable view is `services.json`.
def _pick(keys: list[str]):
    """Return entries projected to `keys`. Keys absent on an entry are
    omitted (not nulled) so the slice stays small. Entries that have none
    of the keys beyond `id` are dropped — e.g. `services.ports.json`
    excludes kind=static entries that have no host_port at all."""
    non_id = [k for k in keys if k != "id"]
    def f(e: dict) -> dict | None:
        if non_id and not any(k in e for k in non_id):
            return None
        return {k: e[k] for k in keys if k in e}
    return f

def _pick_where(keys: list[str], predicate):
    """Like _pick, but drops an entry unless predicate(entry) is true —
    for slices whose filter isn't "has any of these fields" (several
    fields here, like `url`, are on nearly every entry, so _pick's
    generic heuristic wouldn't actually filter anything)."""
    def f(e: dict) -> dict | None:
        if not predicate(e):
            return None
        return {k: e[k] for k in keys if k in e}
    return f

PROJECTIONS = {
    # Bare slug list — smallest possible "what services exist?" answer.
    "services.ids.json":     _pick_where(["id"], lambda e: e.get("lifecycle", {}).get("status") != "sunset"),
    # Picker / menu rendering.
    "services.names.json":   _pick(["id", "name", "lifecycle"]),
    # Catalog overview — enough to render a row without auth/port detail.
    "services.minimal.json": _pick(["id", "name", "mesh", "kind", "category",
                                    "language", "trl", "url", "lifecycle"]),
    # "Build an Open link" — URLs + auth hint, no TRL / deploy fields.
    # params / example_path_source: the declared inputs and where example_path came from
    # (overrides.json, written by bin/sync-service-params.py from each service.yaml).
    "services.urls.json":    _pick(["id", "url", "health_url", "example_path",
                                    "example_path_source", "params",
                                    "auth_help", "lifecycle"]),
    # TRL audits — claude-haiku-trl-batch and friends only need these.
    "services.trl.json":     _pick_where(["id", "trl", "trl_ceiling",
                                    "trl_assessed_at", "trl_assessor", "lifecycle"],
                                    lambda e: e.get("lifecycle", {}).get("status") != "sunset"),
    # Port allocation — kind=static entries fall out (no host_port).
    "services.ports.json":   _pick(["id", "host_port", "container_port"]),
    # fleet-runner deploy targeting.
    "services.deploy.json":  _pick(["id", "mesh", "kind", "runtime",
                                    "language", "repo_url", "lifecycle"]),
    # Declared dependency edges — tiny slice consumed by go-fleet-visualizer
    # and fleet-runner audit-graph. Entries without depends_on are dropped
    # by _pick (since "depends_on" is the only non-id key requested).
    "services.depends.json": _pick(["id", "depends_on"]),
    # MCP-ready services — what the hub's directory filter and
    # go-fleet-mcp-gateway's own onboarding docs read. Explicit
    # predicate (not _pick's generic "has any of these fields"
    # heuristic) because `url` is on nearly every entry regardless of
    # mcp_ready — _pick alone wouldn't filter anything out.
    # access_tier rides along so the gateway can enforce per-service
    # trust tiers without a second registry fetch.
    "services.mcp.json":     _pick_where(
        ["id", "name", "url", "mcp_ready", "mcp_tool_count", "mcp_assessed_at",
         "lifecycle",
         "access_tier"],
        lambda e: e.get("mcp_ready") is True and e.get("lifecycle", {}).get("status") != "sunset",
    ),
}

MESHES = ("0exec", "0crawl", "0docker", "pages", "custom")

# kind = what kind of deployable this is (orthogonal to mesh).
#   container = runs as a Docker service (port, /health, Dockerfile, workspace).
#   static    = static GitHub Pages site (no port, no container, no workspace).
# fleet-runner gates kind-specific operations on this field — kind=static is
# skipped by health/smoke/deploy/clone-missing/audit-port/bump-version.
KIND_BY_MESH = {
    "0exec":  "container",
    "0crawl": "container",
    "0docker": "container",
    "pages":  "static",
    # `custom` = a container service on its own domain, outside the
    # 0exec.com/0crawl.com/0docker.com apexes (e.g. hub.scrapetheworld.org).
    # See `domain:` in overrides.json below — added 2026-09-23 after
    # onboarding hub_scrapetheworld_org needed 4 separate manual overrides
    # (url, auth, cert_domain, network_exposure) just to describe "this
    # service lives on its own domain, not a fleet apex". One `domain:`
    # override now derives all of them consistently, the same way every
    # other mesh already does — see baditaflorin/hub_scrapetheworld_org#28.
    "custom": "container",
}

# Auth defaults per mesh — overridable per-entry in overrides.json.
AUTH_DEFAULTS = {
    "0exec":  {"type": "api_key", "header": "X-API-Key"},
    "0crawl": {"type": "api_key", "header": "X-API-Key"},
    "0docker": {"type": "none"},
    "pages":  {"type": "none"},
    # Custom-domain services are, by definition, not behind the shared
    # 0exec/0crawl keystore gateway -- default to no auth (the service's
    # own login/auth, if any, is out of the registry's concern) rather
    # than accidentally wrapping a public login page in a keystore gate
    # it can never pass. Override per-slug if a given custom domain
    # *should* sit behind the keystore.
    "custom": {"type": "none"},
}

# Language defaults per mesh when no explicit lang-<x> topic is present.
# Container services in baditaflorin/* are overwhelmingly Go; pages are HTML.
LANG_DEFAULTS = {
    "0exec":  "go",
    "0crawl": "go",
    "0docker": "go",
    "pages":  "html",
    "custom": "go",
}

# Runtime defaults — how the service is started/managed. Orthogonal to
# language: a Go service may run under compose, systemd, or as a static
# binary; a Python service under compose or systemd; etc. Default for
# kind=container is compose (every service is docker-compose today);
# default for kind=static is github-pages.
RUNTIME_DEFAULTS_BY_KIND = {
    "container": "compose",
    "static":    "github-pages",
}

RUNTIME_VALUES = {"compose", "systemd", "binary", "k8s", "github-pages", "external"}

# Known language values (must match schema enum).
LANG_VALUES = {"go", "node", "python", "rust", "c", "html", "wasm", "other"}

# Topic shortcuts that imply a language when no explicit lang-<x> topic exists.
# Mirrors the historical tag soup ("node", "c") used before lang-* topics
# were introduced.
LANG_FROM_TAG = {
    "node":   "node",
    "nodejs": "node",
    "python": "python",
    "rust":   "rust",
    "c":      "c",
    "wasm":   "wasm",
    "go":     "go",
}

# Default example query strings by category. Anything more specific should
# go in overrides.json.
DEFAULT_EXAMPLES = {
    "proxy":          "/?url=https://example.com",
    "content":        "/?url=https://example.com",
    "nlp":            "/?url=https://example.com",
    "ocr":            "/?url=https://www.africau.edu/images/default/sample.pdf",
    "search":         "/?query=anthropic+claude",
    "geo":            "/?text=Bucharest",
    "domains":        "/?target=example.com",
    "web_analysis":   "/?url=https://example.com",
    "recon":          "/?target=example.com",
    "security":       "/?target=example.com",
    "infrastructure": "/?target=example.com",
    "visualization":  "/",
    "uncategorized":  "/",
}

_SECRET_PATTERNS = [
    re.compile(r"fb_[a-z0-9]{20,}"),     # 0exec api_key shape
    re.compile(r"\b[a-f0-9]{60,}\b"),    # raw hex master-key shape
]


# ─── GitHub queries ─────────────────────────────────────────────────────

def gh_repos_with_topic(topic: str) -> list[dict]:
    """List baditaflorin/* repos that have a given topic."""
    out = subprocess.run(
        ["gh", "repo", "list", "baditaflorin",
         "--topic", topic, "--limit", "500",
         "--json", "name,description,homepageUrl,url,repositoryTopics,visibility"],
        capture_output=True, text=True, check=True,
    )
    return json.loads(out.stdout)


def normalize_topics(raw_topics: list[dict]) -> list[str]:
    """gh returns repositoryTopics as [{"name": "..."}]."""
    return [t["name"] for t in raw_topics]


# ─── Topic → field extraction ──────────────────────────────────────────

def mesh_of(topics: list[str]) -> str | None:
    for t in topics:
        if t.startswith("mesh-"):
            v = t[len("mesh-"):]
            if v in MESHES:
                return v
    return None


def category_of(topics: list[str]) -> str:
    """GitHub topics force hyphens, but consumer code (hub icons, 0crawl
    dashboard JSON) uses snake_case. Normalize back. Single-word categories
    are unaffected; only multi-word ones like web-analysis → web_analysis."""
    for t in topics:
        if t.startswith("category-"):
            return t[len("category-"):].replace("-", "_")
    return "uncategorized"


def tags_of(topics: list[str]) -> list[str]:
    return sorted({t for t in topics
                   if not t.startswith(("mesh-", "category-", "lang-"))
                   and t != "microservice"})


def language_of(topics: list[str], mesh: str) -> str:
    """Derive primary language for the service.

    Precedence:
      1. Explicit `lang-<x>` topic (e.g. `lang-go`, `lang-node`).
      2. Tag-soup fallback for legacy repos that signal language via a
         category-style topic ("node", "c", etc.).
      3. Mesh default (container meshes → "go"; pages → "html").

    fleet-runner uses this for filters like `--language=go` so a Go
    dep-bump doesn't touch a Node or Python service. UIs use it to badge
    the catalog row.
    """
    for t in topics:
        if t.startswith("lang-"):
            v = t[len("lang-"):]
            if v in LANG_VALUES:
                return v
    for t in topics:
        if t in LANG_FROM_TAG:
            return LANG_FROM_TAG[t]
    return LANG_DEFAULTS[mesh]


# ─── Per-repo → registry entry ─────────────────────────────────────────

# Per-repo slug overrides live in slug.json (single source of truth, shared
# with bin/backfill-host-ports.py). Loaded lazily so a missing or malformed
# file gives a clear error instead of an import-time crash.
def load_slug_overrides() -> dict[str, str]:
    if not SLUG_JSON.exists():
        sys.exit(f"ERROR: {SLUG_JSON} not found (single source of truth for slug map)")
    data = json.loads(SLUG_JSON.read_text())
    if not isinstance(data, dict) or "overrides" not in data:
        sys.exit(f"ERROR: {SLUG_JSON} must be a JSON object with an 'overrides' key")
    ov = data["overrides"]
    if not isinstance(ov, dict):
        sys.exit(f"ERROR: {SLUG_JSON} 'overrides' must be a JSON object")
    return ov


SLUG_OVERRIDES = load_slug_overrides()


def load_renames() -> dict[str, dict]:
    """Load renames.json and return {to_id: rename_record}. Missing file is
    not an error — most fleets don't have renames pending. Schema is
    services-registry/schema/renames.v1.json.

    The returned map is keyed by `to_id` (the new slug) so make_entry can
    look up "what alias should this entry advertise?" in O(1)."""
    if not RENAMES_JSON.exists():
        return {}
    data = json.loads(RENAMES_JSON.read_text())
    if not isinstance(data, dict) or "renames" not in data:
        sys.exit(f"ERROR: {RENAMES_JSON} must be a JSON object with a 'renames' key")
    out: dict[str, dict] = {}
    for r in data.get("renames", []):
        to_id = r.get("to_id")
        if not to_id:
            continue
        # Multiple renames pointing at the same to_id (rare; chained renames
        # collapse here): accumulate aliases.
        if to_id in out:
            out[to_id]["_aliases"].append(r["from_id"])
            out[to_id]["_alias_urls"].append(r["from_url"])
        else:
            out[to_id] = {
                **r,
                "_aliases":    [r["from_id"]],
                "_alias_urls": [r["from_url"]],
            }
    return out


RENAMES = load_renames()


def auth_help_for(auth: dict) -> str:
    """Canonical label for the service-scoped header credential a caller needs."""
    t = auth.get("type")
    if t == "api_key":
        return "API key required in X-API-Key or Authorization: Bearer"
    if t == "none":
        return "no auth"
    return "auth: unknown"


def slug_from_repo_name(name: str, mesh: str) -> str:
    """Strip the leading `go-` prefix for both meshes. Previously this was
    0crawl-only; unified 2026-05-19 so 0exec services also drop the prefix
    (go-js-proxy.0exec.com → js-proxy.0exec.com, etc.). The `renames.json`
    log carries 301-redirect rows for every affected hostname so bookmarks
    keep working through the retire_at date.
    Per-repo overrides above win over the auto-derivation."""
    if name in SLUG_OVERRIDES:
        return SLUG_OVERRIDES[name]
    s = name.replace("_", "-").lower()
    s = s.removeprefix("go-")
    return s


def humanize(slug: str) -> str:
    return " ".join(w.capitalize() for w in slug.split("-"))


def service_url(slug: str, mesh: str, repo: dict, domain: str | None = None) -> str:
    if mesh == "0exec":  return f"https://{slug}.0exec.com"
    if mesh == "0crawl": return f"https://{slug}.0crawl.com"
    if mesh == "0docker": return f"https://{slug}.0docker.com"
    if mesh == "pages":
        # Prefer repo homepage if set, else github.io fallback.
        return repo.get("homepageUrl") or f"https://baditaflorin.github.io/{repo['name']}/"
    if mesh == "custom":
        # No apex to derive a hostname from -- the whole point of mesh
        # `custom` is a domain the fleet doesn't otherwise own a pattern
        # for, so it must be declared explicitly via overrides.json's
        # `domain:` key (see resolved_overrides_for callsite). Fail loud
        # rather than silently emitting a garbage URL: an unregistered
        # custom-domain service is a config gap to fix, not a default to
        # paper over.
        if not domain:
            raise ValueError(
                f"mesh 'custom' requires a domain override for {slug!r} "
                f"(set overrides.json[{slug!r}].domain to the real FQDN)"
            )
        return f"https://{domain}"
    raise ValueError(f"unknown mesh {mesh}")


def health_url(base: str, mesh: str) -> str:
    if mesh == "pages":
        return base  # static sites have no /health
    # Both container meshes advertise the same canonical health path; this
    # is what SERVICE-TEMPLATE.md says every container exposes. The
    # gateway-served `/_gw_health` (no upstream dependency, used by
    # `fleet-runner state snapshot`) stays in the nginx template — but
    # it's not what the registry advertises as the service health probe.
    return f"{base}/health"


# Apex hostname per container mesh — drives both the public URL and the
# wildcard cert directory on the gateway. Centralized so other helpers
# (cert path, future per-apex tweaks) read the same value.
APEX_FOR_MESH = {
    "0exec":  "0exec.com",
    "0crawl": "0crawl.com",
    "0docker": "0docker.com",
}


# Public suffixes with more than one label, where the registrable domain is
# the suffix plus ONE more label (example.co.uk, not co.uk). This is a curated
# subset of the Public Suffix List, not the whole list: it covers the common
# country second-level suffixes and the shared-hosting suffixes under which
# every tenant is a separate registrant. A domain whose suffix is not listed
# here falls back to the last two labels; set `cert_domain:` in overrides.json
# for that one service -- it always wins over this derivation.
MULTI_LABEL_PUBLIC_SUFFIXES = frozenset({
    # United Kingdom
    "co.uk", "org.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk", "ac.uk", "gov.uk", "sch.uk",
    # Romania
    "com.ro", "org.ro", "nom.ro", "tm.ro", "store.ro", "info.ro",
    # Australia / New Zealand
    "com.au", "net.au", "org.au", "edu.au", "gov.au", "id.au", "asn.au",
    "co.nz", "org.nz", "net.nz", "ac.nz", "govt.nz",
    # Asia
    "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp", "co.kr", "or.kr", "co.in", "net.in",
    "org.in", "ac.in", "gov.in", "com.cn", "net.cn", "org.cn", "com.hk", "com.sg",
    "com.tw", "com.tr",
    # Americas / Africa / Europe (other)
    "com.br", "net.br", "org.br", "com.ar", "com.mx", "org.mx", "co.za", "org.za",
    "net.za", "com.pl", "net.pl", "org.pl", "com.ua",
    # Shared hosting: every subdomain is a different registrant, so the
    # "registrable domain" is the tenant's own name under the suffix.
    "github.io", "gitlab.io", "pages.dev", "workers.dev", "netlify.app", "vercel.app",
    "herokuapp.com", "appspot.com", "web.app", "firebaseapp.com", "blogspot.com",
    "azurewebsites.net", "cloudfront.net",
})


def registrable_domain(fqdn: str) -> str:
    """Best-effort apex (registrable domain) for a dotted hostname.

    Normally the last two labels ("hub.scrapetheworld.org" ->
    "scrapetheworld.org"). When the last two labels are a known multi-label
    public suffix (MULTI_LABEL_PUBLIC_SUFFIXES) it is the last three
    ("shop.example.co.uk" -> "example.co.uk"). A hostname that IS a public
    suffix, or has too few labels, is returned unchanged.

    Matching is case-insensitive; the original label case is preserved.
    This is a curated subset of the Public Suffix List, not a full lookup;
    for a suffix it does not know, set `cert_domain:` directly in
    overrides.json -- it always wins over this derivation (see the
    entry-construction copy-through loop)."""
    labels = fqdn.strip(".").split(".")
    if len(labels) < 2:
        return fqdn
    if ".".join(labels[-2:]).lower() in MULTI_LABEL_PUBLIC_SUFFIXES:
        return ".".join(labels[-3:]) if len(labels) >= 3 else fqdn
    return ".".join(labels[-2:])


def wildcard_cert_domain(mesh: str, domain: str | None = None) -> str:
    """Cert directory name on the gateway for container services in this
    mesh. Convention: `wildcard.<apex>` matches the existing fleet-runner
    audit code (`audit_cert_invariants.go`) and the partial helper in
    `wildcard_helper.go`. One wildcard cert per apex covers every service
    on that mesh; deploy time no longer needs per-FQDN issuance.

    For mesh `custom`, <apex> is derived from the service's own `domain`
    override via registrable_domain() -- e.g. a service on
    hub.scrapetheworld.org expects a cert at
    /etc/letsencrypt/live/wildcard.scrapetheworld.org/ (one such cert
    covers every service later added under the same apex, same as the
    fleet's own apexes)."""
    if mesh == "custom":
        return f"wildcard.{registrable_domain(domain)}" if domain else ""
    apex = APEX_FOR_MESH.get(mesh)
    return f"wildcard.{apex}" if apex else ""


# Valid `network_exposure` values, in roughly increasing order of surface
# area. Kept in one place so make_entry / make_external_entry / the schema
# comment / any future audit tooling agree on the exact vocabulary.
NETWORK_EXPOSURE_VALUES = frozenset({
    "loopback", "lan-internal", "gateway-ip-allowlisted",
    "gateway-authenticated", "gateway-public",
})


def compute_network_exposure(entry: dict, ov: dict) -> str | None:
    """Derive `network_exposure` from the same signals that already drive
    fleet-runner nginx-render's template — never hand-declared for the
    ~370 entries where it's a pure function of existing fields. This is
    what keeps the classification from silently drifting out of sync with
    what actually gets rendered (the failure mode that motivated this
    field over the old binary `scope`).

    - kind=static: not a listening service at all — no value applies.
    - cert_domain set (a vhost gets rendered): `scope: internal-only` in
      the resolved overrides ⇒ gateway-ip-allowlisted (exact successor to
      the old scope flag); otherwise derived from auth.type — api_key /
      path_token ⇒ gateway-authenticated, none ⇒ gateway-public.
    - No cert_domain (no vhost intent declared at all): registry data
      alone can't distinguish loopback from lan-internal — that needs
      live evidence (see `fleet-runner audit vhost-drift`). Falls back to
      an explicit manual `network_exposure` override in overrides.json.
    """
    if entry.get("kind") == "static":
        return None
    if entry.get("cert_domain"):
        if ov.get("scope") == "internal-only":
            return "gateway-ip-allowlisted"
        auth_type = (entry.get("auth") or {}).get("type")
        return "gateway-authenticated" if auth_type in ("api_key", "path_token") else "gateway-public"
    manual = ov.get("network_exposure")
    if manual in NETWORK_EXPOSURE_VALUES:
        return manual
    if manual:
        print(f"WARN: {entry.get('id')} has network_exposure={manual!r} in "
              f"overrides.json, not one of {sorted(NETWORK_EXPOSURE_VALUES)} "
              f"— ignoring.", file=sys.stderr)
    else:
        print(f"WARN: {entry.get('id')} has no cert_domain and no "
              f"network_exposure override in overrides.json — left unset. "
              f"Add one (loopback or lan-internal) so audit tooling isn't "
              f"guessing.", file=sys.stderr)
    return None


def validate_scoped_cache_route(entry: dict) -> None:
    """The route is explicit, bounded and confined to the protected cache."""
    if "scoped_cache_route" not in entry:
        return
    route = entry["scoped_cache_route"]
    service_id = entry.get("id", "<unknown>")
    if (service_id != "infrastructure-fetch-cache" or
            entry.get("network_exposure") != "gateway-ip-allowlisted" or
            entry.get("access_tier") != "infra-privileged" or
            not isinstance(entry.get("auth"), dict) or
            entry["auth"].get("type") != "api_key"):
        sys.exit(f"ERROR: {service_id} scoped_cache_route requires the protected cache vhost")
    if not isinstance(route, dict) or set(route) != {"source", "rate_per_second", "burst"}:
        sys.exit(f"ERROR: {service_id} scoped_cache_route requires source, rate_per_second and burst")
    try:
        source = ipaddress.ip_network(route["source"], strict=True)
    except (ValueError, TypeError):
        sys.exit(f"ERROR: {service_id} scoped_cache_route source must be a public IPv4 /32")
    if (source.version != 4 or source.prefixlen != 32 or
            str(source) != route["source"] or not source.network_address.is_global):
        sys.exit(f"ERROR: {service_id} scoped_cache_route source must be a public IPv4 /32")
    for name, maximum in (("rate_per_second", 1000), ("burst", 10000)):
        value = route[name]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
            sys.exit(f"ERROR: {service_id} scoped_cache_route {name} must be an integer between 1 and {maximum}")


def validate_allowed_source_ips(entry: dict) -> None:
    """Validate additive nginx source allow rules fail-closed.

    Only canonical exact-host CIDRs are accepted. Broad networks, bare IPs,
    hostnames, host bits, duplicates, and use outside an IP-allowlisted
    gateway vhost are rejected before a generated registry can be written.
    """
    if "allowed_source_ips" not in entry:
        return
    allowed = entry["allowed_source_ips"]
    service_id = entry.get("id", "<unknown>")
    if not isinstance(allowed, list) or not allowed:
        sys.exit(f"ERROR: {service_id} allowed_source_ips must be a non-empty array")
    if entry.get("network_exposure") != "gateway-ip-allowlisted":
        sys.exit(
            f"ERROR: {service_id} allowed_source_ips is valid only for "
            "network_exposure='gateway-ip-allowlisted'"
        )
    auth = entry.get("auth")
    if not isinstance(auth, dict) or auth.get("type") != "api_key":
        sys.exit(f"ERROR: {service_id} allowed_source_ips requires api_key auth")
    if not all(isinstance(value, str) for value in allowed):
        sys.exit(f"ERROR: {service_id} allowed_source_ips entries must be strings")
    if len(allowed) != len(set(allowed)):
        sys.exit(f"ERROR: {service_id} allowed_source_ips must contain unique entries")
    for value in allowed:
        try:
            network = ipaddress.ip_network(value, strict=True)
        except ValueError:
            sys.exit(
                f"ERROR: {service_id} has invalid allowed_source_ips entry "
                f"{value!r}; use a canonical exact-host CIDR"
            )
        required_prefix = 32 if network.version == 4 else 128
        if network.prefixlen != required_prefix or str(network) != value:
            sys.exit(
                f"ERROR: {service_id} allowed_source_ips entry {value!r} "
                f"must be a canonical /{required_prefix} exact-host CIDR"
            )


def validate_cors(entry: dict) -> None:
    """`cors` is an opt-out switch: absent keeps the fleet default (permissive CORS), `false` removes it.

    `true` would be a no-op that reads like a grant, and any other type is a typo that must not silently keep
    or drop CORS, so only the boolean false is accepted."""
    if "cors" not in entry:
        return
    if entry["cors"] is not False:
        service_id = entry.get("id", "<unknown>")
        sys.exit(f"ERROR: {service_id} cors must be the boolean false (absent keeps the fleet default)")


def validate_public_path_prefixes(entry: dict) -> None:
    """Validate request-path prefixes that bypass the keystore gate fail-closed.

    This is a widening of attack surface (an unauthenticated route on an
    otherwise keystore-gated service), so it is held to the same bar as
    allowed_source_ips: non-empty, unique, strings only, and only on a
    service that actually has a gate to exempt a prefix from.
    """
    if "public_path_prefixes" not in entry:
        return
    prefixes = entry["public_path_prefixes"]
    service_id = entry.get("id", "<unknown>")
    if not isinstance(prefixes, list) or not prefixes:
        sys.exit(f"ERROR: {service_id} public_path_prefixes must be a non-empty array")
    auth = entry.get("auth")
    if not isinstance(auth, dict) or auth.get("type") != "api_key":
        sys.exit(
            f"ERROR: {service_id} public_path_prefixes is valid only for "
            "auth.type='api_key' (a service with no gate has nothing to exempt)"
        )
    if not all(isinstance(value, str) for value in prefixes):
        sys.exit(f"ERROR: {service_id} public_path_prefixes entries must be strings")
    if len(prefixes) != len(set(prefixes)):
        sys.exit(f"ERROR: {service_id} public_path_prefixes must contain unique entries")
    for value in prefixes:
        # Mirrors go-common's own guard at the container layer (KeystoreOpts.
        # PublicPathPrefixes): "" and "/" would make the whole service
        # public, which this field exists to avoid, not enable.
        if value in ("", "/") or not value.startswith("/"):
            sys.exit(
                f"ERROR: {service_id} has invalid public_path_prefixes entry "
                f"{value!r}; must be a path starting with '/', and not '/' itself"
            )


def validate_gateway_jwt_skip(entry: dict) -> None:
    """Validate the gateway JWT-skip flag fail-closed.

    True makes fleet-runner nginx-render let the vhost's /_verify_key
    subrequest answer 200 without asking the keystore when the request carries
    a JWT-SVID (which callers and from where is decided in
    conf.d/_gw_jwt_skip.conf). The gateway adds no trust: the upstream
    receives no X-Auth-* and must verify the JWT-SVID or a key itself. So it
    is accepted only where the internet cannot reach (gateway-ip-allowlisted)
    and where a keystore gate exists to skip (api_key auth). The renderer
    applies the same rule (go_fleet_runner nginx_gateway_jwt_skip.go).
    """
    if "gateway_jwt_skip" not in entry:
        return
    value = entry["gateway_jwt_skip"]
    service_id = entry.get("id", "<unknown>")
    if not isinstance(value, bool):
        sys.exit(f"ERROR: {service_id} gateway_jwt_skip must be a boolean, not {value!r}")
    if not value:
        return
    if entry.get("network_exposure") != "gateway-ip-allowlisted":
        sys.exit(
            f"ERROR: {service_id} gateway_jwt_skip=true is valid only for "
            "network_exposure='gateway-ip-allowlisted'"
        )
    auth = entry.get("auth")
    if not isinstance(auth, dict) or auth.get("type") != "api_key":
        sys.exit(f"ERROR: {service_id} gateway_jwt_skip=true requires api_key auth")


def validate_gateway_rate_limit(entry: dict) -> None:
    """Validate the gateway rate-limit knob fail-closed.

    "allowlisted-sources-exempt" makes fleet-runner nginx-render leave the
    per-IP api_per_ip limit off the catchall location. That is a widening, so
    it is accepted only where it cannot reach the internet: on a
    gateway-ip-allowlisted vhost (whose allow/deny block admits fleet hosts
    alone) that is keystore-gated. Any other value is a typo, refused rather
    than ignored. The renderer applies the same rule (go_fleet_runner
    nginx_gateway_rate_limit.go).
    """
    if "gateway_rate_limit" not in entry:
        return
    value = entry["gateway_rate_limit"]
    service_id = entry.get("id", "<unknown>")
    if value not in ("api_per_ip", "allowlisted-sources-exempt"):
        sys.exit(
            f"ERROR: {service_id} gateway_rate_limit must be 'api_per_ip' or "
            f"'allowlisted-sources-exempt', not {value!r}"
        )
    if value == "api_per_ip":
        return
    if entry.get("network_exposure") != "gateway-ip-allowlisted":
        sys.exit(
            f"ERROR: {service_id} gateway_rate_limit='allowlisted-sources-exempt' "
            "is valid only for network_exposure='gateway-ip-allowlisted'"
        )
    auth = entry.get("auth")
    if not isinstance(auth, dict) or auth.get("type") != "api_key":
        sys.exit(
            f"ERROR: {service_id} gateway_rate_limit='allowlisted-sources-exempt' "
            "requires api_key auth"
        )


def validate_gateway_login_rate_limit(entry: dict) -> None:
    """Keep the opt-in renderer limit on the public app-auth catchall."""
    if "gateway_login_rate_limit" not in entry:
        return
    value = entry["gateway_login_rate_limit"]
    service_id = entry.get("id", "<unknown>")
    if not isinstance(value, bool):
        sys.exit(f"ERROR: {service_id} gateway_login_rate_limit must be boolean")
    if not value:
        return
    auth = entry.get("auth")
    if not isinstance(auth, dict) or auth.get("type") != "none" or entry.get("cors") is not False:
        sys.exit(f"ERROR: {service_id} gateway_login_rate_limit requires auth.type='none' and cors=false")
    for prefix in entry.get("public_path_prefixes", []):
        if "/api/login".startswith(prefix):
            sys.exit(f"ERROR: {service_id} public path prefix {prefix!r} bypasses the login limit")


def make_entry(repo: dict, by_slug: dict, rules: list[dict]) -> dict | None:
    topics = normalize_topics(repo.get("repositoryTopics") or [])
    mesh = mesh_of(topics)
    if mesh is None:
        return None
    slug = slug_from_repo_name(repo["name"], mesh)

    # Resolve overrides in two phases so rules can match on mesh/kind/
    # language/runtime (derived from topics) before per-slug patches
    # apply. Phase 1: build a probe entry with just the derivable axes
    # so rules can match on them. Phase 2: collect rule patches + the
    # per-slug patch into a single `ov` dict the rest of the function
    # consumes verbatim. Per-slug wins over rules.
    kind = KIND_BY_MESH[mesh]
    probe = {
        "id":       slug,
        "mesh":     mesh,
        "kind":     kind,
        "language": language_of(topics, mesh),
        "runtime":  RUNTIME_DEFAULTS_BY_KIND[kind],
        "category": category_of(topics),
    }
    ov, _ = resolved_overrides_for(probe, by_slug, rules)

    cat   = ov.get("category") or category_of(topics)
    # mesh `custom` has no apex to derive a hostname from; overrides.json
    # must declare the real FQDN via `domain:`. Read once here and reused
    # below for both the URL and the wildcard-cert-directory derivation
    # so a single override key drives everything, instead of needing a
    # separate url/cert_domain override each carrying the same domain.
    domain = ov.get("domain")
    # A small number of established services pre-date topic-driven
    # hostname derivation. Their explicit canonical URL is still the
    # authority; the mesh continues to describe their deployment realm.
    base  = ov.get("url") or service_url(slug, mesh, repo, domain)
    auth  = ov.get("auth") or AUTH_DEFAULTS[mesh]
    desc  = ov.get("description") or (repo.get("description") or "").strip()
    name  = ov.get("name") or humanize(slug)
    tags  = ov.get("tags") or tags_of(topics)
    exp   = ov.get("example_path",
                   DEFAULT_EXAMPLES.get(cat, DEFAULT_EXAMPLES["uncategorized"]))

    lang = ov.get("language") or language_of(topics, mesh)
    runtime = ov.get("runtime") or RUNTIME_DEFAULTS_BY_KIND[kind]

    entry = {
        "id":           slug,
        "name":         name,
        "description":  desc,
        "category":     cat,
        "mesh":         mesh,
        # `kind` is the deployment shape (container vs static). Orthogonal
        # to mesh and to auth — gate kind-specific tooling on this field,
        # never on mesh. Adding a new "kind" (serverless, cdn-only, …) is
        # how the fleet absorbs new deployable shapes without rewriting
        # every audit.
        "kind":         kind,
        # `language` drives bulk-operation filters. A Go-only dep bump
        # narrows to language=go; a Node lockfile audit narrows to
        # language=node. UIs render it as a small badge.
        "language":     lang,
        # `runtime` is the deploy-dispatch axis. A `compose` runtime
        # rolls forward via `docker compose pull && up -d`; a `systemd`
        # runtime via `systemctl restart`; a `github-pages` runtime
        # via a Pages CI trigger. Today every container service is
        # compose, but the field is load-bearing for future shapes
        # without re-classifying mesh or language.
        "runtime":      runtime,
        "tags":         sorted(set(tags)),
        "url":          base,
        "health_url":   ov.get("health_url") or health_url(base, mesh),
        "repo_url":     repo["url"],
        "example_path": exp,
        "auth":         dict(auth),
        # Single source of truth for the "what auth does this need" label
        # rendered by every UI (catalog, hub, dashboard). UIs that derive
        # their own label drift (see hub showing "No auth" for api_key
        # services on 2026-05-13). Format: short imperative.
        "auth_help":    auth_help_for(auth),
    }

    # kind=static carries a `pages_url` for the catalog UI; container
    # entries must NOT carry this field (schema enforces).
    if kind == "static":
        entry["pages_url"] = base
        if ov.get("pages_source_branch"):
            entry["pages_source_branch"] = ov["pages_source_branch"]
    else:
        # Container entries carry `cert_domain` pointing at the per-apex
        # wildcard cert directory. fleet-runner reads this verbatim into
        # the nginx vhost's `ssl_certificate /etc/letsencrypt/live/<x>/`
        # path. Overridable per-slug or via $rules as an escape hatch
        # for any future SAN-bundle holdout, but the default derivation
        # is what every service on the apex should use.
        entry["cert_domain"] = wildcard_cert_domain(mesh, domain)

    # Rename log — if this entry is the to_id of one or more renames, emit
    # `aliases` (old slugs) and `alias_urls` (old hostnames) so by-id lookups
    # in older tooling still resolve. fleet-runner nginx-render reads these
    # to emit 301-redirect vhosts from each alias_url -> url. The canonical
    # log lives in renames.json (schema: schema/renames.v1.json).
    if entry["id"] in RENAMES:
        r = RENAMES[entry["id"]]
        entry["aliases"]    = sorted(set(r["_aliases"]))
        entry["alias_urls"] = sorted(set(r["_alias_urls"]))
        if r.get("status"):
            entry["rename_status"] = r["status"]
        if r.get("retire_at"):
            entry["rename_retire_at"] = r["retire_at"]

    for k in ("lifecycle", "trl", "trl_evidence", "trl_ceiling", "trl_ceiling_reason",
              "trl_assessed_at", "trl_assessor",
              # ADR-0039 explicit placement eligibility. Absence remains
              # meaningful; a declared override must reach services.json.
              "placement",
              # Quality contracts are deliberately private: their metrics,
              # regression commands and evidence belong to fleet review, not
              # the untrusted public catalog projection.
              "quality_contract",
              "host_port", "container_port", "port",
              # Private producer-to-service routing approval. This is
              # deny-by-default (absence means proxy via the public mesh),
              # and must be set in overrides.json after a functional,
              # self-authenticated direct-call check.
              "internal_direct",
              # Declared service-to-service dependency edges. Static
              # counterpart to the live graph in go-fleet-graph. Set
              # via overrides.json; fleet-runner audit-graph diffs
              # declared vs observed.
              "depends_on",
              # A curated auth-help string may be stricter than the generic
              # auth-type fallback (for example, header-only credentials).
              "auth_help",
              # The service's declared inputs (name/required/type/description/
              # example), copied from its service.yaml into overrides.json by
              # bin/sync-service-params.py; `example_path_source` marks an
              # example_path built from them rather than from a tested request.
              "params", "example_path_source",
              # Hostnames that identify this service in bounded runtime
              # graph events. These are telemetry aliases only and never
              # alter nginx or request routing.
              "graph_target_hosts",
              # Render-time vhost knobs (consumed by fleet-runner
              # nginx-render). Per-service patches via overrides.json
              # or via $rules; not derived from any other source.
              "static_fallback_key", "cert_domain", "rewrite_token_path",
              "vhost",
              # Additional server_name aliases (rendered into nginx vhost
              # alongside the canonical Domain). E.g. pixel.0exec.com as
              # an alias for go-fleet-pixel.0exec.com. Wildcard cert
              # `*.<root>` already covers any subdomain, so no per-alias
              # cert is needed; DNS A records must be created separately.
              "extra_server_names",
              # Additional exact source-IP allow rules for an already
              # gateway-ip-allowlisted vhost. These are additive: the
              # renderer retains its standard loopback/LAN/gateway rules.
              # This is operational metadata and intentionally not public.
              "allowed_source_ips", "scoped_cache_route",
              # Request path prefixes that bypass the keystore gate entirely
              # (fleet-runner nginx-render → PublicPathPrefixes; the matching
              # container-side knob is go-common's KeystoreOpts.
              # PublicPathPrefixes / server.WithKeystoreAuthPublicPrefixes).
              # For a handler whose own unguessable value is its access
              # control — an out-of-band callback catcher keyed on a random,
              # one-shot token in the path, reached by a caller that can
              # never hold this service's key — not a way to make a route
              # convenient to call. validate_public_path_prefixes() above
              # enforces the same "" / "/" refusal as the container layer.
              # Operational metadata; intentionally not public.
              "public_path_prefixes",
              # Gateway per-IP rate limit for the catchall location
              # (fleet-runner nginx-render → RateLimitExempt).
              # "allowlisted-sources-exempt" leaves api_per_ip off a
              # gateway-ip-allowlisted vhost: a remote runtime host sends all
              # of its pool replicas from one egress address, so one per-IP
              # bucket throttled them against each other (2026-10-19, fetch
              # cache). validate_gateway_rate_limit() above refuses it on any
              # vhost the internet can reach. Operational metadata; not public.
              "gateway_rate_limit",
              # Opt-in, application-authenticated vhost login limit. This
              # metadata does not make the service public or provide auth.
              "gateway_login_rate_limit",
              # Gateway skip of the keystore check for a request that carries
              # a JWT-SVID (fleet-runner nginx-render -> GatewayJWTSkip,
              # conf.d/_gw_jwt_skip.conf). The upstream must verify the JWT
              # itself and refuse a request with no identity and no key;
              # validate_gateway_jwt_skip() above allows it only on a
              # keystore-gated gateway-ip-allowlisted vhost. Operational
              # metadata; not public.
              "gateway_jwt_skip",
              # Egress routing — `proxy_egress: true` flags services that
              # must route outbound HTTP via the Webshare residential
              # proxy (FLEET.md §6 — active scanners hitting bug-bounty
              # targets). Driven by the `proxy-egress-by-category` $rule
              # in overrides.json so adding a new scanner is one category
              # tag, not a per-service.yaml line.
              "proxy_egress",
              # SPA dashboards with websocket panels (e.g. fleet-grafana)
              # set `ui_cookie_bridge: true` to opt into the cookie-based
              # auth fallback + Upgrade/Connection headers in the nginx
              # template. Per-slug or expand-child override only.
              "ui_cookie_bridge",
              # Per-service CORS opt-out. The gateway template includes
              # snippets/cors.conf (Access-Control-Allow-Origin *, a 204 for
              # any OPTIONS preflight) in every vhost; `cors: false` renders
              # the vhost without it (fleet-runner nginx-render → NoCORS) so a
              # cookie-authenticated browser UI (the hub) answers no
              # cross-origin preflight. Only the boolean false is meaningful;
              # validate_cors() refuses anything else. Operational; not public.
              "cors",
              # NOTE: `scope` is deliberately NOT copied through anymore —
              # it's consumed as an input signal by compute_network_exposure()
              # below (13 slugs still set `scope: internal-only` in
              # overrides.json), but the output field is `network_exposure`.
              # See docs/adr/0032-network-exposure.md.
              # Gateway upstreams are private deployment policy. They live in
              # fleet-state/nginx-upstreams.json and must never be generated
              # from the public service catalog.
              # Per-service nginx proxy_read_timeout override (ADR 0230
              # follow-up #1). Fleet default is 60s; slow page-scrapers
              # set "120s", python-proxy sets "300s". Consumed by
              # fleet-runner nginx-render → ProxyReadTimeout field.
              "proxy_read_timeout",
              # `served_by: "<name>"` marks an entry whose vhost is routed by the
              # gateway to a different deployment (upstream in fleet-state
              # nginx-upstreams.json). No container is expected on the docker
              # hosts for it; container audits and fleet-selftest-poll skip
              # the dockerhost check. A name, never a URL; not public.
              "served_by",
              # MCP readiness (fleet-wide MCP support, Phase 3). Set by
              # bin/audit_mcp_ready.py, which reads the aggregated tool
              # list from go-fleet-mcp-gateway's GET /gateway/tools (the
              # gateway already live-probes every container service's
              # /agent.json every REGISTRY_REFRESH — this just mirrors
              # that finding into the registry instead of re-probing).
              # Never hand-set true; a service earns it by actually
              # serving /agent.json and showing up in the gateway's
              # aggregation.
              "mcp_ready", "mcp_tool_count", "mcp_assessed_at",
              # Gated-tool trust tier (PUBLIC_FIELDS already exposes it —
              # see comment there). Set by operator review in
              # overrides.json; was defined as a public field but never
              # actually copied from overrides into the built entry,
              # so every real regen silently dropped it. Fixed 2026-08-23.
              "access_tier",
              # Coolify application UUID, written into overrides.json by
              # bin/backfill-coolify-uuids.py for runtime=coolify
              # services. go_fleet_runner/deploy_coolify.go needs this to
              # know which Coolify app to redeploy. Same drop bug as
              # access_tier above — fixed 2026-08-23.
              "coolify_app_uuid",
              # Catalog-display version, hand-set per slug by TRL-audit
              # commits. NOTE: this is informational only — deploy
              # drift-detection reads `service.yaml` `version` from
              # origin/main via `git show`, not this field (see
              # CLAUDE.md "Recipe — Deploying a service"). Never had a
              # generate.py copy path at all (175 overrides.json slugs
              # set it; only pentest-notify carried it in services.json,
              # via a hand-edit made specifically to dodge a full regen
              # — see commit 93e93cb). Fixed 2026-08-23.
              "version"):
        if k in ov:
            entry[k] = ov[k]

    ne = compute_network_exposure(entry, ov)
    if ne:
        entry["network_exposure"] = ne

    return entry


# ─── Build + safety checks ─────────────────────────────────────────────

def assert_no_secrets(entries: list[dict]) -> None:
    blob = json.dumps(entries)
    for pat in _SECRET_PATTERNS:
        m = pat.search(blob)
        if m:
            sys.exit(f"ERROR: secret-shaped value in output: {m.group(0)[:8]}…  "
                     f"check overrides.json and any topic value.")


def load_overrides() -> dict:
    """Load overrides.json.

    Backward-compat shape: top-level keys are slug names; values are
    patch dicts merged into the rendered registry entry for that slug.

    Extended (2026-05-14): keys starting with `$` are reserved metadata,
    NOT slugs. The only metadata key today is `$rules`, a list of
    bulk-override rules of the form:

        {
          "name": "phone-extractor-san-cert",
          "match": {                         # any-of within a field, all-of across fields
            "ids":      ["a11y-quick", …],   # explicit slug list, OR
            "mesh":     "0crawl",            # mesh filter, OR
            "category": "domains",           # category filter, OR
            "language": "go",                # language filter, OR
            "kind":     "container"          # kind filter
          },
          "patch": { "cert_domain": "phone-extractor.0crawl.com" },
          "why":   "46 vhosts share phone-extractor's SAN cert; SAN list is the actual covered set"
        }

    Rules apply in declaration order; the per-slug entry (if any) wins
    over rules. Use `fleet-runner overrides list / explain / audit` to
    see the resolved patch per service. This shape lets you encode "46
    services have the same cert_domain" as one rule instead of 46
    near-identical per-slug entries.
    """
    if not OVERRIDES_JSON.exists():
        return {}
    data = json.loads(OVERRIDES_JSON.read_text())
    if not isinstance(data, dict):
        sys.exit(f"ERROR: {OVERRIDES_JSON} must be a JSON object (slug → patch)")
    return data


def split_overrides(raw: dict) -> tuple[dict, list[dict], list[dict], list[dict]]:
    """Separate per-slug patches from `$rules` / `$expand` / `$external` metadata."""
    rules = raw.get("$rules") or []
    if not isinstance(rules, list):
        sys.exit(f"ERROR: $rules in {OVERRIDES_JSON} must be an array of rule objects")
    expansions = raw.get("$expand") or []
    if not isinstance(expansions, list):
        sys.exit(f"ERROR: $expand in {OVERRIDES_JSON} must be an array of expansion specs")
    externals = raw.get("$external") or []
    if not isinstance(externals, list):
        sys.exit(f"ERROR: $external in {OVERRIDES_JSON} must be an array of external-entry specs")
    by_slug = {k: v for k, v in raw.items() if not k.startswith("$")}
    return by_slug, rules, expansions, externals


def rule_matches(rule: dict, entry: dict) -> bool:
    """Return True iff `entry` satisfies all of `rule.match`'s clauses.

    Each clause is "any-of": `ids: [a, b]` matches if entry.id is a OR b;
    `categories: [a, b]` matches if entry.category is a OR b.
    Different fields are "all-of": id must match AND mesh must match,
    etc.

    Defensive: a match clause whose ONLY keys are unrecognized would
    silently match every entry (the all-of loop has nothing to fail
    on) — almost certainly a typo (`categories` vs `category`, etc.).
    We require at least one recognized key, otherwise refuse to match.
    An empty match clause also matches nothing for the same reason."""
    m = rule.get("match") or {}
    if not m:
        return False
    KNOWN = {"ids", "mesh", "kind", "language", "runtime", "category", "categories"}
    if not (set(m) & KNOWN):
        return False
    if "ids" in m and entry["id"] not in m["ids"]:
        return False
    if "categories" in m and entry.get("category") not in m["categories"]:
        return False
    for k in ("mesh", "kind", "language", "runtime", "category"):
        if k in m and entry.get(k) != m[k]:
            return False
    return True


def resolved_overrides_for(entry: dict, by_slug: dict, rules: list[dict]) -> tuple[dict, list[str]]:
    """Return (resolved_patch, applied_rule_names) for one entry.

    Resolution: rules first (in declaration order), per-slug last.
    Patches are shallow-merged — later writes overwrite earlier."""
    out: dict = {}
    applied: list[str] = []
    for r in rules:
        if rule_matches(r, entry):
            out.update(r.get("patch") or {})
            applied.append(r.get("name") or "<unnamed>")
    if entry["id"] in by_slug:
        out.update(by_slug[entry["id"]])
    return out, applied


def expand_entry(parent: dict, spec: dict, by_slug: dict, rules: list[dict]) -> list[dict]:
    """Generate N child entries from one parent + an `$expand` spec.

    A child inherits the parent's derived axes (mesh, kind, language,
    runtime, repo_url, auth, …) and overlays per-child patches. Each
    child has its own slug → its own url + health_url + host_port, so
    `allocate-port` and `audit registry-host-port-set` see them as
    distinct services. Per-slug overrides and `$rules` are re-applied
    on top so the normal patch flow (wildcard cert, proxy_egress, …)
    still works.
    """
    children = spec.get("children") or []
    out: list[dict] = []
    for patch in children:
        if "id" not in patch:
            sys.exit(f"ERROR: $expand spec '{spec.get('name','?')}' child is missing 'id'")
        child = dict(parent)
        child.update(patch)
        slug = child["id"]
        mesh = child["mesh"]
        synth_repo = {
            "name":        parent.get("repo_url", "").rsplit("/", 1)[-1],
            "url":         parent.get("repo_url", ""),
            "homepageUrl": parent.get("url"),
        }
        base = service_url(slug, mesh, synth_repo)
        child["url"]        = base
        child["health_url"] = health_url(base, mesh)
        child["name"]       = patch.get("name") or humanize(slug)
        ov, _ = resolved_overrides_for(child, by_slug, rules)
        for k, v in ov.items():
            child[k] = v
        out.append(child)
    return out


def make_external_entry(spec: dict) -> dict:
    """Build a standalone registry entry from an `$external` spec.

    External entries register third-party / upstream containers that run
    on the dockerhost but are NOT part of the fleet repo set (no
    `mesh-*` GitHub topic, no fleet-runner ownership of the compose
    file). Classic case: `ghcr.io/plausible/community-edition` mounted
    by hand at `/opt/services/plausible/` and listening on a host port.

    Why register them at all: `fleet-runner allocate-port` and `audit
    registry-host-port-set` derive the in-use port set from the
    registry. A live container without a registry entry is a silent
    squatter — the allocator re-hands-out its port and the next deploy
    clobbers the compose file (the 2026-05-19 plausible/fleet-persona
    incident). One row here is the difference between "the allocator
    knows" and "the allocator lies."

    Required fields: `id`, `host_port`, `repo_url` (upstream source).
    Sensible defaults filled in for the rest. `runtime` defaults to
    `external` — the documented "runs outside the fleet, included for
    reference only" runtime that gates deploy/build tooling off.
    `$rules` are NOT applied to external entries: cert_domain /
    proxy_egress / etc. are fleet-managed knobs that have no meaning
    for an upstream-managed third-party container.
    """
    if not isinstance(spec, dict):
        sys.exit(f"ERROR: $external entry must be an object: {spec!r}")
    if "id" not in spec:
        sys.exit(f"ERROR: $external entry missing 'id': {spec}")
    if "host_port" not in spec:
        sys.exit(f"ERROR: $external entry '{spec['id']}' missing 'host_port' "
                 f"— the whole point of $external is to claim a host port "
                 f"so allocate-port knows it's taken.")
    if "repo_url" not in spec:
        sys.exit(f"ERROR: $external entry '{spec['id']}' missing 'repo_url' "
                 f"(upstream source — e.g. https://github.com/plausible/community-edition).")

    slug = spec["id"]
    auth = spec.get("auth") or {"type": "none"}
    name = spec.get("name") or humanize(slug)
    host_port = spec["host_port"]
    url = spec.get("url") or f"http://dockerhost:{host_port}"
    health = spec.get("health_url") or f"{url.rstrip('/')}/health"

    entry: dict = {
        "id":           slug,
        "name":         name,
        "description":  spec.get("description", ""),
        "category":     spec.get("category", "infrastructure"),
        "mesh":         spec.get("mesh", "0exec"),
        "kind":         spec.get("kind", "container"),
        "language":     spec.get("language", "other"),
        "runtime":      spec.get("runtime", "external"),
        "tags":         sorted(set(spec.get("tags") or ["external"])),
        "url":          url,
        "health_url":   health,
        "repo_url":     spec["repo_url"],
        "example_path": spec.get("example_path", "/"),
        "auth":         dict(auth),
        "auth_help":    auth_help_for(auth),
        "host_port":    host_port,
    }
    if "container_port" in spec:
        entry["container_port"] = spec["container_port"]
    for k in ("lifecycle", "trl", "trl_evidence", "trl_ceiling", "trl_ceiling_reason",
              "trl_assessed_at", "trl_assessor",
              "external_compose_dir", "external_image",
              "depends_on"):
        if k in spec:
            entry[k] = spec[k]

    # External entries never get a cert_domain (no fleet-managed vhost),
    # so this always falls to the manual-override branch — see
    # compute_network_exposure(). `scope` is intentionally excluded from
    # the copy-through above; it's an input to that computation, not an
    # output field.
    ne = compute_network_exposure(entry, spec)
    if ne:
        entry["network_exposure"] = ne

    return entry


CI_RESOURCES_FIELDS = ("mem_class", "mem_peak_p95_bytes", "mem_peak_max_bytes", "runs", "confidence")


def apply_ci_resources(entries: list[dict], path: Path = CI_RESOURCES_JSON) -> None:
    """Merge the measured CI build profile (ci-resources.json, derived by
    bin/ci_resources.py) into each entry as `ci_resources`. Absent file or a
    repo with no measurement leaves the entry untouched. Not in PUBLIC_FIELDS,
    so it stays out of services-public.json and the slices."""
    if not path.exists():
        return
    doc = json.loads(path.read_text())
    by_id: dict[str, dict] = {}
    for repo in doc.get("repos", {}).values():
        for service_id in repo.get("ids", []):
            by_id[service_id] = repo
    for entry in entries:
        repo = by_id.get(entry["id"])
        if repo is None:
            continue
        merged = {k: repo[k] for k in CI_RESOURCES_FIELDS}
        merged["measured_at"] = repo["last_seen"]
        entry["ci_resources"] = merged


def build(overrides: dict) -> list[dict]:
    by_slug, rules, expansions, externals = split_overrides(overrides)
    seen: dict[str, dict] = {}
    for mesh in MESHES:
        for repo in gh_repos_with_topic(f"mesh-{mesh}"):
            entry = make_entry(repo, by_slug, rules)
            if entry is None:
                continue
            if entry["id"] in seen:
                print(f"WARN: duplicate slug {entry['id']} (kept first)", file=sys.stderr)
                continue
            seen[entry["id"]] = entry

    # $expand — one GitHub repo emits N catalog entries. Use this when a
    # compose project ships multiple independently-addressable services
    # (different host_ports, different *.<mesh>.com hostnames) inside one
    # repo. Classic case: go-fleet-metrics-hub → fleet-discovery +
    # fleet-grafana + fleet-prometheus. When the children later split
    # into their own repos with their own mesh-* topic, drop the
    # expansion entry and the per-repo topic-derived entries take over.
    for spec in expansions:
        parent_repo = spec.get("parent_repo")
        if not parent_repo:
            sys.exit(f"ERROR: $expand spec missing parent_repo: {spec}")
        parent = None
        for e in seen.values():
            if e.get("repo_url", "").rsplit("/", 1)[-1] == parent_repo:
                parent = e
                break
        if parent is None:
            print(f"WARN: $expand spec '{spec.get('name','?')}' parent_repo "
                  f"'{parent_repo}' not found — add the mesh-* topic to that "
                  f"repo so the generator picks it up, then rerun.",
                  file=sys.stderr)
            continue
        for child in expand_entry(parent, spec, by_slug, rules):
            if child["id"] in seen:
                print(f"WARN: $expand child slug {child['id']} duplicates an "
                      f"existing entry (kept original)", file=sys.stderr)
                continue
            seen[child["id"]] = child
        if spec.get("replace_parent"):
            seen.pop(parent["id"], None)

    # $external — third-party containers (Plausible, …) that run on the
    # dockerhost outside the fleet repo set. They have no mesh-* topic
    # so make_entry() never sees them; without a registry row, their
    # host_port is invisible to allocate-port. One row here keeps the
    # allocator honest. See ADR-0031.
    for spec in externals:
        entry = make_external_entry(spec)
        if entry["id"] in seen:
            print(f"WARN: $external entry slug {entry['id']} duplicates an "
                  f"existing entry (kept original)", file=sys.stderr)
            continue
        seen[entry["id"]] = entry

    # This is deliberately not an $external entry: private services are
    # first-party workloads with an explicit private
    # deployment lane. Their source records carry no public URLs or auth
    # metadata, declare the IaC-owned lifecycle that generic runner deploy
    # must reject before runtime operations, and all public projections drop
    # them below.
    private_entries = load_private_services()
    validate_private_cluster_placements(private_entries)
    for entry in private_entries:
        if entry["id"] in seen:
            sys.exit(f"ERROR: private service id {entry['id']!r} duplicates a public registry entry")
        seen[entry["id"]] = entry

    entries = sorted(seen.values(), key=lambda e: (e.get("mesh", "private"), e["id"]))
    for entry in entries:
        validate_allowed_source_ips(entry)
        validate_scoped_cache_route(entry)
        validate_public_path_prefixes(entry)
        validate_cors(entry)
        validate_gateway_rate_limit(entry)
        validate_gateway_login_rate_limit(entry)
        validate_gateway_jwt_skip(entry)
    apply_ci_resources(entries)
    return entries


def write_summary(entries: list[dict]) -> str:
    from collections import Counter
    visible_entries = catalog_entries(entries)
    by_mesh = Counter(e["mesh"] for e in visible_entries)
    by_kind = Counter(e["kind"] for e in visible_entries)
    by_lang = Counter(e["language"] for e in visible_entries)
    by_cat  = Counter(e["category"] for e in visible_entries)
    lines = ["# Registry summary", f"total: {len(visible_entries)}", "", "## by kind"]
    lines += [f"  {n:3d}  {k}" for k, n in by_kind.most_common()]
    lines += ["", "## by mesh"]
    lines += [f"  {n:3d}  {m}" for m, n in by_mesh.most_common()]
    lines += ["", "## by language"]
    lines += [f"  {n:3d}  {l}" for l, n in by_lang.most_common()]
    lines += ["", "## by category"]
    lines += [f"  {n:3d}  {c}" for c, n in by_cat.most_common()]
    txt = "\n".join(lines) + "\n"
    SUMMARY_TXT.write_text(txt)
    return txt


def merge_selected_entry(
    existing: list[dict], generated: list[dict], service_id: str
) -> list[dict]:
    """Replace exactly one existing registry row with its generated source row."""
    old_matches = [i for i, entry in enumerate(existing) if entry.get("id") == service_id]
    new_matches = [entry for entry in generated if entry.get("id") == service_id]
    if len(old_matches) != 1:
        raise ValueError(f"expected exactly one existing entry for {service_id!r}; found {len(old_matches)}")
    if len(new_matches) != 1:
        raise ValueError(f"expected exactly one generated entry for {service_id!r}; found {len(new_matches)}")
    old_entry = existing[old_matches[0]]
    generated_entry = new_matches[0]
    ordered_entry = {
        key: generated_entry[key]
        for key in old_entry
        if key in generated_entry
    }
    ordered_entry.update({key: value for key, value in generated_entry.items() if key not in ordered_entry})
    result = list(existing)
    result[old_matches[0]] = ordered_entry
    return result


def update_selected_entries(blob: str, generated: list[dict], service_ids: list[str]) -> tuple[list[dict], str]:
    """Apply `--only` for several ids from one build: each requested row is
    replaced by its generated row (merge_selected_entry), every other byte of
    services.json is preserved (replace_selected_entry_json)."""
    entries = json.loads(blob)
    for service_id in service_ids:
        entries = merge_selected_entry(entries, generated, service_id)
        generated_entry = next(entry for entry in entries if entry.get("id") == service_id)
        blob = replace_selected_entry_json(blob, generated_entry, service_id)
    return json.loads(blob), blob


def replace_selected_entry_json(blob: str, generated_entry: dict, service_id: str) -> str:
    """Replace one JSON array object while preserving every other source byte."""
    if generated_entry.get("id") != service_id:
        raise ValueError(f"generated row ID does not match {service_id!r}")
    decoder = json.JSONDecoder()
    pos = len(blob) - len(blob.lstrip())
    if pos >= len(blob) or blob[pos] != "[":
        raise ValueError("services.json must contain a top-level array")
    pos += 1
    matches = []
    while pos > 0 and pos < len(blob):
        while pos < len(blob) and blob[pos].isspace():
            pos += 1
        if pos >= len(blob) or blob[pos] == "]":
            break
        start = pos
        item, end = decoder.raw_decode(blob, pos)
        if isinstance(item, dict) and item.get("id") == service_id:
            matches.append((start, end))
        pos = end
        while pos < len(blob) and blob[pos].isspace():
            pos += 1
        if pos < len(blob) and blob[pos] == ",":
            pos += 1
        elif pos < len(blob) and blob[pos] == "]":
            break
        else:
            raise ValueError("malformed services.json array separator")
    if len(matches) != 1:
        raise ValueError(f"expected exactly one existing entry for {service_id!r}; found {len(matches)}")
    start, end = matches[0]
    line_start = blob.rfind("\n", 0, start) + 1
    indent = " " * (start - line_start)
    replacement = json.dumps(generated_entry, indent=2).replace("\n", "\n" + indent)
    return blob[:start] + replacement + blob[end:]


def write_slices(entries: list[dict]) -> list[tuple[str, int, int]]:
    """Emit every projection in PROJECTIONS as a compact JSON file next to
    services.json. Returns (filename, entry_count, byte_size) per slice
    so main() can print a summary. Slices are pure derivatives — never
    hand-edit; rerun `bin/generate.py [--slices-only]` to rebuild."""
    visible_entries = catalog_entries(entries)
    out = []
    for fname, proj in PROJECTIONS.items():
        sliced = [v for v in (proj(e) for e in visible_entries) if v is not None]
        blob = json.dumps(sliced, separators=(",", ":")) + "\n"
        (ROOT / fname).write_text(blob)
        out.append((fname, len(sliced), len(blob)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print diff, don't write")
    ap.add_argument("--slices-only", action="store_true",
                    help="rebuild only the sliced projection files from the "
                         "existing services.json (skips the GitHub fetch)")
    ap.add_argument("--only", metavar="SERVICE_ID[,SERVICE_ID...]",
                    help="update existing registry entries (comma-separated ids) from "
                         "current sources, preserving all other entries; one build")
    args = ap.parse_args()

    only_ids: list[str] = []
    if args.only is not None:
        only_ids = [part.strip() for part in args.only.split(",") if part.strip()]
        if not only_ids:
            ap.error("--only requires a service ID")
        if len(set(only_ids)) != len(only_ids):
            ap.error("--only lists a service ID twice")
    if args.slices_only and args.only is not None:
        ap.error("--only cannot be combined with --slices-only")

    if args.slices_only:
        if not SERVICES_JSON.exists():
            sys.exit(f"ERROR: {SERVICES_JSON} does not exist — run without "
                     f"--slices-only first to build the full registry")
        entries = json.loads(SERVICES_JSON.read_text())
        for fname, n, sz in write_slices(entries):
            print(f"  {fname:28s}  {n:4d} entries  {sz:7d} bytes")
        n, sz = write_public_mirror(entries)
        print(f"  {'services-public.json':28s}  {n:4d} entries  {sz:7d} bytes")
        return 0

    overrides = load_overrides()
    generated = build(overrides)
    if args.only is not None:
        if not SERVICES_JSON.exists():
            sys.exit(f"ERROR: {SERVICES_JSON} does not exist — cannot update one entry")
        existing_blob = SERVICES_JSON.read_text()
        try:
            entries, new_blob = update_selected_entries(existing_blob, generated, only_ids)
        except (ValueError, StopIteration) as exc:
            sys.exit(f"ERROR: {exc}")
    else:
        entries = generated
        new_blob = json.dumps(entries, indent=2) + "\n"
    assert_no_secrets(entries)
    if args.dry_run:
        old = SERVICES_JSON.read_text() if SERVICES_JSON.exists() else ""
        if new_blob == old:
            print("no changes")
            return 0
        # Compact diff: counts only
        old_entries = json.loads(old) if old else []
        added   = {e["id"] for e in entries}     - {e["id"] for e in old_entries}
        removed = {e["id"] for e in old_entries} - {e["id"] for e in entries}
        print(f"+{len(added)} new entries: {sorted(added)[:10]}{'…' if len(added) > 10 else ''}")
        print(f"-{len(removed)} removed entries: {sorted(removed)[:10]}{'…' if len(removed) > 10 else ''}")
        old_by_id = {e["id"]: e for e in old_entries}
        new_by_id = {e["id"]: e for e in entries}
        updated = sorted(k for k in set(old_by_id) & set(new_by_id) if old_by_id[k] != new_by_id[k])
        print(f"~{len(updated)} updated entries: {updated[:10]}{'…' if len(updated) > 10 else ''}")
        return 0

    SERVICES_JSON.write_text(new_blob)
    print(write_summary(entries))
    print("\n## slices")
    for fname, n, sz in write_slices(entries):
        print(f"  {fname:28s}  {n:4d} entries  {sz:7d} bytes")
    n, sz = write_public_mirror(entries)
    print(f"  {'services-public.json':28s}  {n:4d} entries  {sz:7d} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
