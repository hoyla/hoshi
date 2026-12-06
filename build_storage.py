"""Disk planning and retention for build-bundle.sh, on the connected build Mac."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

RECORDS = ("MANIFEST.txt", "bundle.env", "SHA256SUMS")
MARKER = "BUILD-NOT-FINISHED.txt"
INSTALLER = re.compile(r"Docker-\d+-arm64\.dmg|Ollama-darwin-v?\d[\w.-]*\.zip|OllamaSetup-v?\d[\w.-]*\.exe")
GB = 10**9


def gib(size):
    return f"{size / 2**30:.2f} GiB"


def disk_size(path):
    # Allocated blocks, including hidden files, as in du -sh on the build Mac.
    output = subprocess.check_output(["du", "-skx", str(path)])
    return int(output.split(None, 1)[0]) * 1024


def can_resume(path, profile, explicit=False):
    marker = path / MARKER
    if marker.is_symlink() or not marker.is_file():
        return False
    lines = marker.read_text().splitlines()
    if not lines or not lines[0].startswith("A build into this folder started at "):
        return False
    previous = next((line for line in lines if line.startswith("Build options: ")), None)
    # Older builders recorded no options. Their output can be resumed by name.
    return previous == profile or (previous is None and explicit)


def output_folder(root, requested, day, profile=None):
    if requested:
        path = Path(requested).resolve()
    else:
        base = root / "dist" / ("translation-bundle-" + day)
        # A cleanup can free a lower-numbered name while a later one is unfinished.
        today = [p for p in base.parent.glob(base.name + "*")
                 if re.fullmatch(re.escape(base.name) + r"(?:-\d+)?", p.name)]
        pending = [p for p in today if not p.is_symlink() and can_resume(p, profile)]
        path = base
        if pending:
            path = max(pending, key=lambda p: (p / MARKER).stat().st_mtime_ns)
        else:
            number = 1
            while path.is_symlink() or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
                number += 1
                path = base.with_name(f"{base.name}-{number}")
    path.mkdir(parents=True, exist_ok=True)
    if any(path.iterdir()) and not can_resume(path, profile, explicit=bool(requested)):
        raise ValueError(f"{path} already holds files for another build. Choose a fresh --out folder.")
    return path.resolve()


def signature(root, path):
    """Identify only completed bundles and our versioned installer cache files."""
    if path.parent not in (root / "dist", root / ".cache") or path.resolve() != path:
        raise ValueError("outside the build folders or a symbolic link")
    stamp = path.stat()
    identity = hashlib.sha256(f"{stamp.st_dev}:{stamp.st_ino}:{stamp.st_ctime_ns}".encode())
    if path.parent == root / ".cache":
        if not path.is_file() or not INSTALLER.fullmatch(path.name):
            raise ValueError("unrecognised cache file")
        return identity.hexdigest(), "cached installer"
    if path.is_mount() or not path.name.startswith("translation-bundle-") or (path / MARKER).exists():
        raise ValueError("unfinished or unrecognised build")
    for name in RECORDS:
        if not (path / name).is_file() or (path / name).is_symlink():
            raise ValueError(f"missing build record {name}")
    env = (path / "bundle.env").read_bytes()
    built = re.search(rb"^BUNDLE_BUILT_UTC=([0-9TZ:-]+)$", env, re.M)
    manifest = (path / "MANIFEST.txt").read_bytes()
    if not built or not manifest.startswith(b"Offline translation bundle\n"):
        raise ValueError("unrecognised build record")
    sums = (path / "SHA256SUMS").read_bytes()
    listed = {}
    for line in sums.decode().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  \./(.+)", line)
        if not match:
            raise ValueError("incomplete checksum list")
        listed[match[2]] = match[1]
    for name, data in (("MANIFEST.txt", manifest), ("bundle.env", env)):
        if listed.get(name) != hashlib.sha256(data).hexdigest():
            raise ValueError(f"{name} differs from the checksum list")
    identity.update(sums)
    # Leave a bundle alone if somebody saved extra files inside it after release.
    seen = set()
    for folder, dirs, files in os.walk(path, onerror=raise_error):
        dirs.sort()
        for name in dirs:
            subdir = Path(folder) / name
            if subdir.is_symlink() or subdir.is_mount():
                raise ValueError(f"contains a link or mounted volume at {name}")
        for name in sorted(files):
            item = Path(folder) / name
            if item.is_symlink() or not item.is_file():
                raise ValueError(f"contains a link or special file at {name}")
            if name == ".DS_Store" or name.startswith("._"):
                continue
            rel = item.relative_to(path).as_posix()
            stat = item.stat()
            identity.update(os.fsencode(f"{rel}\0{stat.st_ino}:{stat.st_ctime_ns}\n"))
            if rel != "SHA256SUMS":
                seen.add(rel)
    if seen != set(listed):
        raise ValueError("files differ from the bundle inventory")
    return identity.hexdigest(), built[1].decode()


def archive(root, path):
    parent = root / "build-records"
    if parent.is_symlink():
        raise ValueError(f"{parent} is a symbolic link")
    parent.mkdir(exist_ok=True)
    dest = parent / path.name
    def matches(folder):
        return folder.is_dir() and not folder.is_symlink() and all(
            (folder / name).is_file() and not (folder / name).is_symlink()
            and (folder / name).read_bytes() == (path / name).read_bytes() for name in RECORDS)

    if dest.exists() and not matches(dest):
        digest = hashlib.sha256((path / "SHA256SUMS").read_bytes()).hexdigest()
        dest = parent / f"{path.name}-{digest}"
    if not dest.exists() and not dest.is_symlink():
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            staged = Path(tmp) / "records"
            staged.mkdir()
            for name in RECORDS:
                shutil.copyfile(path / name, staged / name)
            staged.rename(dest)
    if not matches(dest):
        raise ValueError(f"could not verify the archive at {dest}")
    if (root / ".git").exists():
        # Stage just the records so the release survives later cleanup of untracked files.
        files = [str((dest / name).relative_to(root)) for name in RECORDS]
        subprocess.run(["git", "--literal-pathspecs", "-C", str(root), "add", "--", *files], check=True)
    print(f"Build records saved in {dest}")


def remove(root, entries):
    for item, expected in entries:
        path = Path(item)
        actual, _ = signature(root, path)
        if actual != expected:
            raise ValueError(f"{path} changed since it was listed. Keeping it.")
        if path.parent == root / "dist":
            archive(root, path)
            shutil.rmtree(path)
        else:
            path.unlink()
        print(f"Removed {path}")


def inventory(root, out, current):
    entries = []
    for pattern in ("dist/translation-bundle-*", ".cache/*"):
        for path in sorted(root.glob(pattern)):
            if path == out or path in out.parents or out in path.parents or path.name in current:
                continue
            if path.parent.name == ".cache" and not INSTALLER.fullmatch(path.name):
                continue
            try:
                token, label = signature(root, path)
            except (OSError, ValueError) as exc:
                if path.resolve() == path and path.is_dir() and not path.is_mount():
                    print(f"  {gib(disk_size(path)):>12}  keeping {path} ({exc})")
                else:
                    print(f"  Keeping {path} ({exc})")
                continue
            size = disk_size(path)
            print(f"  {gib(size):>12}  {label}  {path}")
            entries.append((str(path), token, size))
    return entries


def reusable_model_bytes(store, name, tag):
    manifest = store / "manifests/registry.ollama.ai/library" / name / tag
    present = 0
    try:
        for layer in json.loads(manifest.read_bytes())["layers"]:
            digest = layer["digest"]
            if re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                blob = store / "blobs" / digest.replace(":", "-")
                if blob.is_file() and blob.stat().st_size == layer["size"]:
                    present += blob.stat().st_size
    except (OSError, KeyError, TypeError, ValueError):
        # An interrupted pull may still need any of these bytes.
        return 0
    return present


def estimates(args, out, current, cache):
    """Estimated additional host writes. Docker separately measures its VM capacity."""
    mac = "mac" in args.targets.split(",")
    windows = "windows" in args.targets.split(",")
    downloads = {current["mac"]: 0.23}
    output = 0.23 if mac else 0
    if mac and args.desktop == "1":
        downloads[current["docker"]] = 0.6
        output += 0.6
    if windows:
        downloads[current["windows"]] = 1.9
        output += 1.9
    if args.langs:
        print("Language subset selected. Its Docker archive size is additional and will vary.")
    else:
        output += 11 * len(args.targets.split(","))
    sizes = {"translategemma:12b": 8.11, "translategemma:4b": 3.30}
    for model in set(args.models.split(",")):
        if model not in sizes:
            print(f"Size of {model} is additional and will vary.")
            continue
        # A completed manifest in a resumed build identifies the blobs already on disk.
        name, tag = model.split(":")
        present = reusable_model_bytes(out / "ollama/models", name, tag)
        output += max(0, sizes[model] - present / GB)
    missing = sum(size for name, size in downloads.items() if not (cache / name).is_file())
    return [(out, output * GB, "bundle"), (cache, missing * GB, "downloads"),
            (args.work, GB, "temporary working files")]


def shortages(budgets):
    volumes = {}
    for path, size, label in budgets:
        volumes.setdefault(path.stat().st_dev, []).append((path, size, label))
    short = {}
    for dev, writes in volumes.items():
        required = sum(size for _, size, _ in writes)
        locations = [f"{label} in {path}" for path, _, label in writes]
        available = shutil.disk_usage(writes[0][0]).free
        print(f"  {gib(available)} free, about {gib(required)} needed for " + ", ".join(locations))
        if available < required:
            short[dev] = required - available
    return short


def yes(prompt):
    try:
        return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def prepare(root, args):
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
    profile = "Build options: " + json.dumps([args.targets, args.models, args.langs, args.desktop,
                                              args.lt_version, args.docker_build, args.ollama])
    out = output_folder(root, args.out, today, profile)
    current = {"docker": f"Docker-{args.docker_build}-arm64.dmg",
               "mac": f"Ollama-darwin-{args.ollama}.zip", "windows": f"OllamaSetup-{args.ollama}.exe"}
    print("Earlier builds and cached installers eligible for removal:")
    candidates = inventory(root, out, current.values())
    if not candidates:
        print("  None")
    evaluation = root / ".cache/evaluation"
    if evaluation.is_dir():
        print(f"Evaluation files in {evaluation}: {gib(disk_size(evaluation))} (kept)")
    print("Estimated space for this build, grouped by filesystem:")
    budgets = estimates(args, out, current, root / ".cache")
    short = shortages(budgets)
    print("Allow additional space wherever Docker stores its disk image. A new all-language image"
          " needs about 12 GB in Docker's older store or 30 GB in its containerd store per architecture."
          " The builder checks VM capacity when the base image is available.")
    entries = [(p, token) for p, token, _ in candidates]
    interactive = sys.stdin.isatty()
    if not interactive:
        for p, token in entries:
            print("Manual removal: " + shlex.join(["python3", str(root / "build_storage.py"), "remove", p, token]))
    if short:
        early = [(p, token) for p, token, _ in candidates if Path(p).stat().st_dev in short]
        for p, _, size in candidates:
            dev = Path(p).stat().st_dev
            if dev in short:
                short[dev] -= size
        if not interactive or args.policy == "keep" or any(n > 0 for n in short.values()):
            raise ValueError("insufficient estimated free space. Free space on the volume shown or choose another --out.")
        print("The following items could make room before the build starts:")
        for path, _ in early:
            print(f"  {path}")
        if not yes("Remove these NOW, even if the build fails?"):
            raise ValueError("insufficient estimated free space to proceed")
        remove(root, early)
        entries = [entry for entry in entries if entry not in early]
        if shortages(budgets):
            raise ValueError("still insufficient free space after cleanup")
    prune = False
    if entries and interactive:
        prune = args.policy == "prune"
        if args.policy == "ask":
            prune = yes("Remove the listed remaining items after the bundle succeeds?")
    (args.work / "prune.json").write_text(json.dumps(entries if prune else []))
    (args.work / "output").write_text(str(out))
    (args.work / "profile").write_text(profile + "\n")


def raise_error(error):
    raise error


def publish_checksums(out):
    # Keep the marker through the atomic rename. A stopped hash pass can resume.
    for name in (MARKER, "bundle.env", "MANIFEST.txt"):
        record = out / name
        if not record.is_file() or record.is_symlink():
            raise ValueError(f"cannot complete {out}: missing build record {name}")
    temporary = out / "SHA256SUMS.tmp"
    names = []
    for folder, _, files in os.walk(out, onerror=raise_error):
        for name in files:
            path = Path(folder) / name
            rel = path.relative_to(out).as_posix()
            if rel in (MARKER, "SHA256SUMS", temporary.name) or name == ".DS_Store" or name.startswith("._"):
                continue
            if not path.is_symlink() and path.is_file():
                names.append("./" + rel)
    names.sort(key=os.fsencode)
    temporary.unlink(missing_ok=True)
    with temporary.open("xb") as handle:
        for start in range(0, len(names), 128):
            subprocess.run(["shasum", "-a", "256", *names[start:start + 128]],
                           cwd=out, stdout=handle, check=True)
    temporary.replace(out / "SHA256SUMS")
    (out / MARKER).unlink()


def finish(root, work):
    out = Path((work / "output").read_text())
    publish_checksums(out)
    try:
        remove(root, json.loads((work / "prune.json").read_text()))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"bundle is ready at {out}, but cleanup stopped: {exc}") from exc


def lock(fd):
    # The shell owns the open file description until the build exits.
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ValueError("another build or cleanup is running in this checkout") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("prepare")
    plan.add_argument("root", type=Path)
    plan.add_argument("work", type=Path)
    for name in ("out", "targets", "models", "langs", "desktop", "lt_version", "docker_build", "ollama", "policy"):
        plan.add_argument(name)
    done = commands.add_parser("finish")
    done.add_argument("root", type=Path)
    done.add_argument("work", type=Path)
    manual = commands.add_parser("remove")
    manual.add_argument("path")
    manual.add_argument("token")
    args = parser.parse_args()
    if args.command == "prepare":
        lock(9)
        prepare(args.root, args)
    elif args.command == "finish":
        finish(args.root, args.work)
    else:
        root = Path(__file__).resolve().parent
        with (root / ".cache/build.lock").open("a") as handle:
            lock(handle)
            remove(root, [(args.path, args.token)])


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"Build storage: {error}")
