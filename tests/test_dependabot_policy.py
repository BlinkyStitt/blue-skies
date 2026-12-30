import json
from datetime import UTC, datetime

import pytest

from scripts.dependabot_automerge import check_manifest
from scripts.dependabot_policy import action, action_changes, check_locks, inventory

NOW = datetime(2026, 12, 29, tzinfo=UTC)
LOCK = """version = 4
[[package]]
name = "direct"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "one"
[[package]]
name = "transitive"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "two"
"""
BASE = {"Cargo.lock": LOCK}
HEAD = {"Cargo.lock": LOCK.replace('checksum = "two"', 'checksum = "three"')}


def registry(timestamp, *, advisory=None):
    def read(url, body=None):
        if url.endswith("/querybatch"):
            assert body is not None
            assert [q["package"]["name"] for q in body["queries"]] == [
                "direct",
                "transitive",
            ]
            result = {"vulns": [{"id": "GHSA-test"}]} if advisory else {}
            return json.dumps({"results": [result, {}]})
        assert url.endswith("/transitive/1.0.0")
        return json.dumps(
            {"version": {"created_at": timestamp, "checksum": "three", "yanked": False}}
        )

    return read


def test_release_cutoff_uses_transitive_artifacts():
    check_locks(BASE, HEAD, now=NOW, read=registry("2026-12-26T00:00:00Z"))
    with pytest.raises(ValueError, match="too recent"):
        check_locks(BASE, HEAD, now=NOW, read=registry("2026-12-26T00:00:01Z"))


def test_fresh_advisory_holds_even_unchanged_package():
    read = registry("2026-12-25T00:00:00Z", advisory=True)
    with pytest.raises(ValueError, match=r"GHSA-test \(existing\)"):
        check_locks(BASE, HEAD, now=NOW, read=read)


def test_missing_coverage_and_untrusted_sources_hold():
    with pytest.raises(ValueError, match="coverage"):
        check_locks(BASE, {})
    with pytest.raises(ValueError, match="Unsupported Cargo source"):
        inventory("Cargo.lock", LOCK.replace("registry+", "git+"))
    with pytest.raises(ValueError, match="timezone"):
        check_locks(BASE, HEAD, now=NOW, read=registry("2026-12-20T00:00:00"))


def test_action_tag_must_resolve_to_exact_commit():
    def read(url):
        if "/releases/" in url:
            return json.dumps(
                {
                    "immutable": True,
                    "draft": False,
                    "prerelease": False,
                    "tag_name": "v1.2.3",
                    "published_at": "2026-12-20T00:00:00Z",
                }
            )
        return json.dumps({"object": {"type": "commit", "sha": "a" * 40}})

    assert action("owner/action", "v1.2.3", "a" * 40, read).version == "1.2.3"
    with pytest.raises(ValueError, match="pinned commit"):
        action("owner/action", "v1.2.3", "b" * 40, read)


def test_unexpected_artifact_hash_blocks():
    wrong = {"Cargo.lock": HEAD["Cargo.lock"].replace('"three"', '"unknown"')}
    with pytest.raises(ValueError, match="checksum mismatch"):
        check_locks(BASE, wrong, now=NOW, read=registry("2026-12-25T00:00:00Z"))


def test_manifest_cannot_change_execution_or_bypass_the_lockfile():
    old = '{"dependencies": {"a": "1"}, "scripts": {"test": "test"}}'
    new = old.replace('"1"', '"2"')
    check_manifest("package.json", old, new, {"pnpm-lock.yaml"})
    with pytest.raises(ValueError, match="frozen lockfile"):
        check_manifest("package.json", old, new, set())
    with pytest.raises(ValueError, match="more than dependencies"):
        check_manifest(
            "package.json", old, new.replace(': "test"', ': "true"'), {"pnpm-lock.yaml"}
        )


def test_action_update_may_replace_only_the_pin():
    old = f"      - uses: owner/action@{'a' * 40} # v1.2.3"
    new = f"      - uses: owner/action@{'b' * 40} # v1.2.4"
    assert action_changes(old, new) == [("owner/action", "v1.2.4", "b" * 40)]
    with pytest.raises(ValueError, match="Unexpected workflow change"):
        action_changes(old, new.replace("owner/action", "other/action"))


def test_nested_action_age_and_advisory_are_required():
    root = ("owner/action", "v1.2.3", "a" * 40)
    child = ("owner/nested", "v2.0.0", "b" * 40)

    def files(repository, sha):
        assert (repository, sha) in {(root[0], root[2]), (child[0], child[2])}
        if repository == child[0]:
            return {
                "action.yml": "runs: {using: node24, main: dist/index.js}",
                "package.json": "{}",
            }
        return {
            "action.yml": (
                "runs:\n  using: composite\n  steps:\n"
                f"    - uses: {child[0]}@{child[2]} # {child[1]}\n"
            )
        }

    def registry_for(child_date, advisory=False):
        def read(url, data=None):
            if data:
                assert data["queries"][-1] == {"commit": child[2]}
                result = {"vulns": [{"id": "GHSA-nested"}]} if advisory else {}
                return json.dumps({"results": [{}, {}, {}, result]})
            pin = child if "/nested/" in url else root
            if "/git/" in url:
                return json.dumps({"object": {"type": "commit", "sha": pin[2]}})
            return json.dumps(
                {
                    "immutable": True,
                    "draft": False,
                    "prerelease": False,
                    "tag_name": pin[1],
                    "published_at": child_date
                    if pin == child
                    else "2026-12-20T00:00:00Z",
                }
            )

        return read

    kwargs = {"now": NOW, "actions": (root,), "action_files": files}
    old = "2026-12-26T00:00:00Z"
    check_locks({}, {}, read=registry_for(old), **kwargs)
    with pytest.raises(ValueError, match="too recent"):
        check_locks({}, {}, read=registry_for("2026-12-26T00:00:01Z"), **kwargs)
    with pytest.raises(ValueError, match="GHSA-nested"):
        check_locks({}, {}, read=registry_for(old, advisory=True), **kwargs)
    with pytest.raises(ValueError, match="Nested action lacks"):
        check_locks(
            {},
            {},
            now=NOW,
            actions=(root,),
            read=registry_for(old),
            action_files=lambda _repo, _sha: {
                "action.yml": "runs: {using: composite, steps: [{uses: 'owner/nested@v2'}]}",
            },
        )
