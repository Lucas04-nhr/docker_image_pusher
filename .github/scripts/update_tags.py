"""Move the pinned tags in images.txt to the newest matching upstream tags.

Only tags with at least three version numbers (or sha-<commit> tags) count as pinned. Floating tags
such as latest, v3 or 8.4 are left alone, because docker.yaml already re-syncs them by digest.

Usage: update_tags.py [--dry-run] [images.txt]
"""
import json
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# How many leading version numbers must stay the same. The default is 1 (stay on the major version).
SERIES_LENGTH = {
    "mysql": 2,  # 8.4 and 9.7 are separate LTS series
}
# Images where every release since the pinned one is kept, not only the newest.
KEEP_ALL_NEW = {"ghcr.io/moesnow/march7thassistant"}

VERSION = re.compile(r"(v?)(\d+(?:[.-]\d+)*)(?:-rc\.?(\d+))?((?:-[a-z][\w.-]*)?)")
SHA_TAG = re.compile(r"sha-[0-9a-f]{7,40}")
MIN_NUMBERS = 3
STABLE = float("inf")


def parse(tag):
    """Return (flavour, sort key), or None when the tag is not a full version."""
    match = VERSION.fullmatch(tag)
    if not match:
        return None
    prefix, numbers, candidate, suffix = match.groups()
    numbers = tuple(int(number) for number in re.split(r"[.-]", numbers))
    if len(numbers) < MIN_NUMBERS:
        return None
    return (prefix, suffix), (numbers, int(candidate) if candidate else STABLE)


def series(image, numbers):
    # Calendar versions such as 2026.12.26 have no major version to stay on.
    if numbers[0] >= 2000:
        return ()
    return numbers[: SERIES_LENGTH.get(image, 1)]


def skopeo(*args):
    for attempt in range(3):
        try:
            result = subprocess.run(
                ["skopeo", *args], capture_output=True, text=True, timeout=60, check=True
            )
            return json.loads(result.stdout)
        except subprocess.SubprocessError:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def docker_ref(image):
    """Add the registry that Docker implies, which skopeo wants spelled out."""
    first, _, rest = image.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        return f"docker://{image}"
    return f"docker://docker.io/{image if rest else 'library/' + image}"


def inspect(image, tag, platform, *options):
    os_name, arch, *variant = platform.split("/")
    override = ["--override-os", os_name, "--override-arch", arch]
    if variant:
        override += ["--override-variant", variant[0]]
    return skopeo(*override, "inspect", *options, f"{docker_ref(image)}:{tag}")


def has_platform(image, tag, platform):
    """A tag can be listed before the image for our platform has been pushed."""
    try:
        config = inspect(image, tag, platform, "--config")
    except subprocess.SubprocessError:
        return False
    return config.get("architecture") == platform.split("/")[1]


def update_versions(image, platform, tags, available):
    """Return ({old tag: [new tags]}, notices) for the version tags of one image."""
    groups = {}
    for tag in tags:
        if parsed := parse(tag):
            flavour, key = parsed
            groups.setdefault((flavour, series(image, key[0])), []).append((key, tag))

    changes, notices = {}, []
    for (flavour, current_series), pinned in groups.items():
        pinned.sort()
        current_key, current_tag = pinned[-1]
        newer, other_series = [], []
        for tag in available:
            parsed = parse(tag)
            if not parsed or parsed[0] != flavour or parsed[1] <= current_key:
                continue
            key = parsed[1]
            if key[1] != STABLE and current_key[1] == STABLE:
                continue  # never go from a stable release to a release candidate
            (newer if series(image, key[0]) == current_series else other_series).append((key, tag))

        if other_series:
            notices.append(f"{image}:{current_tag}: {max(other_series)[1]} is available in a newer series")

        newer.sort(reverse=True)
        if image in KEEP_ALL_NEW:
            found = [tag for _, tag in reversed(newer) if has_platform(image, tag, platform)]
            if found:
                changes |= {tag: [] for _, tag in pinned}
                changes[pinned[0][1]] = found
        else:
            found = next((tag for _, tag in newer if has_platform(image, tag, platform)), None)
            if found:
                changes[current_tag] = [found]
    return changes, notices


def update_sha(image, platform, tags, available):
    """Commit tags have no order, so follow the commit that latest was built from."""
    pinned = [tag for tag in tags if SHA_TAG.fullmatch(tag)]
    if not pinned:
        return {}
    latest = inspect(image, "latest", platform)
    revision = (latest.get("Labels") or {}).get("org.opencontainers.image.revision", "")
    matches = [tag for tag in available if SHA_TAG.fullmatch(tag) and revision.startswith(tag[4:])]
    if not matches:
        raise LookupError("no sha- tag matches the revision of latest")
    if matches[0] in pinned:
        return {}
    if inspect(image, matches[0], platform)["Digest"] != latest["Digest"]:
        raise LookupError(f"{matches[0]} and latest are different images")
    return {pinned[-1]: [matches[0]]}


def check(item):
    (image, platform), tags = item
    try:
        available = skopeo("list-tags", docker_ref(image))["Tags"]
        changes, notices = update_versions(image, platform, tags, available)
        return changes | update_sha(image, platform, tags, available), notices, None
    except Exception as error:
        detail = (getattr(error, "stderr", None) or str(error)).strip()
        return {}, [], f"{image}: {type(error).__name__}: {detail}"


def split_entry(line):
    """Return ((image, platform), tag), or None for lines without a pinned tag."""
    if not line.strip() or line.lstrip().startswith("#"):
        return None
    ref = line.split()[-1]
    image, colon, tag = ref.rpartition(":")
    if not colon or "/" in tag or "@" in ref or not (parse(tag) or SHA_TAG.fullmatch(tag)):
        return None
    platform = re.search(r"--platform[ =](\S+)", line)
    return (image, platform.group(1) if platform else "linux/amd64"), tag


def annotate(level, message):
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level} file=images.txt::{message}")


def main():
    args = sys.argv[1:]
    dry_run = "--dry-run" in args
    path = Path(next((arg for arg in args if not arg.startswith("--")), "images.txt"))
    lines = path.read_text().splitlines(keepends=True)

    pinned = {}
    for line in lines:
        if entry := split_entry(line):
            pinned.setdefault(entry[0], []).append(entry[1])

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = dict(zip(pinned, pool.map(check, pinned.items())))

    output, summary = [], []
    for line in lines:
        entry = split_entry(line)
        changes = results[entry[0]][0] if entry else {}
        if not entry or entry[1] not in changes:
            output.append(line)
            continue
        (image, _), tag = entry
        new_tags = changes[tag]
        output += [line.replace(f"{image}:{tag}", f"{image}:{new}") for new in new_tags]
        summary.append(f"- {image}: {tag} -> {', '.join(new_tags) or 'removed'}")

    notices = [notice for _, found, _ in results.values() for notice in found]
    errors = [error for _, _, error in results.values() if error]
    for notice in notices:
        annotate("notice", notice)
    for error in errors:
        annotate("warning", error)

    print("\n".join(summary) or "All pinned tags are up to date.")
    if summary and not dry_run:
        path.write_text("".join(output))
    if "GITHUB_OUTPUT" in os.environ:
        delimiter = f"REPORT_{uuid.uuid4().hex}"
        reports = {
            "summary": summary,
            "notices": [f"- {notice}" for notice in notices],
            "warnings": [f"- {' '.join(error.split())}" for error in errors],
        }
        with open(os.environ["GITHUB_OUTPUT"], "a") as file:
            file.write(f"failed={len(errors)}\n")
            for name, items in reports.items():
                file.write(f"{name}<<{delimiter}\n" + "\n".join(items) + f"\n{delimiter}\n")


if __name__ == "__main__":
    main()
