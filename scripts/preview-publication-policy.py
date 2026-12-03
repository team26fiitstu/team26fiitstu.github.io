"""Read-only rehearsal of the proposed publication exception."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

SITE = "team26fiitstu/team26fiitstu.github.io"
SOURCE = "team26fiitstu/naomi-documents"
BRANCH = "automation/document-publication"
PUBLISHER = "team26-documents-publisher[bot]"
INDEX = "public/documents.json"
PDF = re.compile(r"docs/[a-z0-9]+(?:-[a-z0-9]+)*\.pdf")


def gh(*args):
    return subprocess.check_output(["gh", *args])


def api(path):
    return json.loads(gh("api", path))


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def indexed_paths(content):
    index = json.loads(content)
    require(index["schemaVersion"] == 1, "Unsupported document index")
    paths = {entry["pdf"] for entry in index["documents"]}
    require(all(PDF.fullmatch(path) for path in paths), "Unexpected PDF path")
    return {"public/" + path for path in paths}


def blob_id(content):
    return hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()


def verify_files(artifact, source_sha, base_index, files, blobs):
    require((artifact / "source-sha.txt").read_text().strip() == source_sha,
            "The artifact was built from a different source commit")
    old_paths = indexed_paths(base_index)
    index = (artifact / "documents.json").read_bytes()
    new_paths = indexed_paths(index)
    expected = {INDEX: index}
    expected.update({path: (artifact / Path(path).relative_to("public")).read_bytes()
                     for path in new_paths})

    for file in files:
        path = file["filename"]
        status = file["status"]
        require(
            (status in {"added", "modified"} and path in expected)
            or (status == "removed" and path in old_paths - new_paths),
            "PR changes a file outside the publication: " + path,
        )

    for path, content in expected.items():
        blob = blobs.get(path, {})
        require(blob.get("mode") == "100644" and blob.get("sha") == blob_id(content),
                "Site file differs from the source artifact: " + path)

    require(not (old_paths - new_paths) & blobs.keys(),
            "Previously indexed PDFs still exist in the PR")


def verify_publication(number, pr):
    require(pr["head"]["repo"]["full_name"] == SITE and pr["head"]["ref"] == BRANCH,
            "Publication must use the dedicated branch in the website repository")
    body = pr.get("body") or ""
    link = re.search(rf"(?m)^- Merged PR: https://github\.com/{re.escape(SOURCE)}/pull/([0-9]+)$", body)
    commit = re.search(r"(?m)^- Source commit: `([a-f0-9]{40})`$", body)
    require(link and commit, "Publication PR is missing its source PR or commit")
    source_sha = commit[1]
    source_pr = api(f"repos/{SOURCE}/pulls/{link[1]}")
    require(
        source_pr["merged"] and source_pr["base"]["ref"] == "main"
        and source_pr["merge_commit_sha"] == source_sha,
        "Source PR was not merged into main at the claimed commit",
    )
    require(f"- Source PR author: @{source_pr['user']['login']}" in body.splitlines(),
            "Publication PR names a different source author")

    runs = api(f"repos/{SOURCE}/actions/workflows/publish-methodologies.yml/runs"
               f"?branch=main&head_sha={source_sha}")["workflow_runs"]
    run = next((run for run in runs if run["event"] in {"push", "workflow_dispatch"}
                and run["conclusion"] == "success"), None)
    require(run, "No successful source publication workflow for that commit")
    head = pr["head"]["sha"]
    tree_sha = api(f"repos/{SITE}/git/commits/{head}")["tree"]["sha"]
    tree = api(f"repos/{SITE}/git/trees/{tree_sha}?recursive=1")
    require(not tree["truncated"], "Website tree was truncated")
    blobs = {entry["path"]: entry for entry in tree["tree"] if entry["type"] == "blob"}
    pages = json.loads(gh("api", "--paginate", "--slurp", f"repos/{SITE}/pulls/{number}/files"))
    files = [file for page in pages for file in page]
    require(len(files) == pr["changed_files"], "PR file list is incomplete or changed during the check")
    base_index = gh("api", "-H", "Accept: application/vnd.github.raw+json",
                    f"repos/{SITE}/contents/{INDEX}?ref={pr['base']['sha']}")

    with tempfile.TemporaryDirectory() as temp:
        gh("run", "download", str(run["id"]), "--repo", SOURCE,
           "--name", "documents-and-index", "--dir", temp)
        verify_files(Path(temp), source_sha, base_index, files, blobs)

    current = api(f"repos/{SITE}/pulls/{number}")
    require(current["head"]["sha"] == head and current["base"]["sha"] == pr["base"]["sha"]
            and current["body"] == pr["body"] and current["state"] == "open",
            "PR changed during verification. Run the preview again.")
    print(f"Publication content verified for website commit {head}.")
    print("Native GitHub review and build requirements still apply.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int)
    number = parser.parse_args().pr
    pr = api(f"repos/{SITE}/pulls/{number}")
    require(pr["state"] == "open" and pr["base"]["ref"] == "main",
            "Expected an open website PR targeting main")
    author = pr["user"]
    if author["login"] == PUBLISHER and author["type"] == "Bot":
        verify_publication(number, pr)
    else:
        print("Ordinary PR. The publication exception does not apply.")
        print(gh("pr", "view", str(number), "--repo", SITE, "--json",
                 "reviewDecision", "--jq", ".reviewDecision").decode().strip())


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Policy preview failed: {error}") from None
