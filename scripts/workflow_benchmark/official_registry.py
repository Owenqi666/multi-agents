"""Register FeatureBench's fixed fast cohort using immutable Docker Hub Linux manifests."""

import concurrent.futures
import fcntl
import hashlib
import json

import requests
from pyarrow import parquet

DATA = "76b4a4566e04f4bcc13c35125d4f301791efa736"
EVALUATOR = "08b25d95421f65d4600d387c5cf74e5bb3756a20"
PARQUET_SHA = "d775855a031b0fb5932ff7fdf4512ce733fbc6716528395bf15cbad22df5d2c3"
MEDIA = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def cohort(root):
    path = root / "data/fast.parquet"
    if file_sha(path) != PARQUET_SHA:
        raise ValueError("Fixed fast parquet checksum differs")
    # Selection sees only public identifiers, before reading private test/material fields.
    rows = parquet.read_table(
        path, columns=["repo", "instance_id", "image_name"]
    ).to_pylist()

    def key(kind, value):
        return hashlib.sha256(f"wb-featurebench-v1|{kind}|{value}".encode()).hexdigest()

    by_repo = {}
    for row in rows:
        by_repo.setdefault(row["repo"], []).append(row)
    assert len(rows) == 100 and len(by_repo) == 18
    ordered = [
        min(by_repo[repo], key=lambda r: key("case", r["instance_id"]))
        for repo in sorted(by_repo, key=lambda n: key("repo", n))
    ]
    codes = ["P1", "P2", *(f"F{i:02}" for i in range(1, 13))]
    return dict(zip(codes, ordered[:14], strict=True))


def manifest(row):
    from featurebench.utils.docker_images import canonical_docker_hub_image_name

    name = canonical_docker_hub_image_name(row["image_name"])
    if not name or not name.startswith("docker.io/"):
        raise ValueError("Expected official Docker Hub source image")
    remote = name.removeprefix("docker.io/")
    repo, _, tag = remote.partition(":")
    tag = tag or "latest"
    auth = requests.get(
        "https://auth.docker.io/token",
        params={"service": "registry.docker.io", "scope": f"repository:{repo}:pull"},
        timeout=30,
    )
    auth.raise_for_status()
    headers = {"Authorization": "Bearer " + auth.json()["token"], "Accept": MEDIA}
    api = f"https://registry-1.docker.io/v2/{repo}"

    def fetch(ref):
        response = requests.get(f"{api}/manifests/{ref}", headers=headers, timeout=60)
        response.raise_for_status()
        digest = "sha256:" + hashlib.sha256(response.content).hexdigest()
        if response.headers["Docker-Content-Digest"] != digest or (
            ref.startswith("sha256:") and ref != digest
        ):
            raise ValueError("Registry manifest content digest differs")
        return digest, response.json()

    index, data = fetch(tag)
    amd64 = index
    if "manifests" in data:
        matches = [
            m["digest"]
            for m in data["manifests"]
            if m["platform"]["os"] == "linux"
            and m["platform"]["architecture"] == "amd64"
        ]
        if len(matches) != 1:
            raise ValueError("Expected one Linux amd64 manifest")
        amd64, data = fetch(matches[0])
    config = data["config"]["digest"]
    config_result = requests.get(f"{api}/blobs/{config}", headers=headers, timeout=60)
    config_result.raise_for_status()
    if "sha256:" + hashlib.sha256(config_result.content).hexdigest() != config:
        raise ValueError("Config digest differs")
    platform = config_result.json()
    if (platform["os"], platform["architecture"]) != ("linux", "amd64"):
        raise ValueError("Wrong image platform")
    return dict(
        row,
        docker_repository="docker.io/" + repo,
        tag=tag,
        tag_digest=index,
        image_digest=amd64,
        config_digest=config,
        platform="linux/amd64",
        compressed_layer_bytes=sum(layer["size"] for layer in data["layers"]),
    )


def register(root):
    with (root / "registered-images.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _register_locked(root)


def _register_locked(root):
    destination = root / "registered-images.json"
    seal = root / "registered-images.sha256"
    if destination.exists():
        value = read(destination)
        expected = cohort(root)
        if (
            value["data_sha"] != DATA
            or value["evaluator_sha"] != EVALUATOR
            or list(value["cases"]) != list(expected)
            or any(
                value["cases"][code].get(field) != item[field]
                for code, item in expected.items()
                for field in ("repo", "instance_id", "image_name")
            )
        ):
            raise ValueError("Existing registration has a different identity")
        if seal.is_file():
            if file_sha(destination) != seal.read_text().strip():
                raise ValueError("Existing image digest registration was modified")
            return value
        # Complete a registration interrupted between writing the data and checksum.
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            verified = dict(
                zip(expected, pool.map(manifest, expected.values()), strict=True)
            )
        if verified != value["cases"]:
            raise ValueError("Unsealed registration differs from registry")
        seal.write_text(file_sha(destination) + "\n")
        return value
    selected = cohort(root)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(
            zip(selected, pool.map(manifest, selected.values()), strict=True)
        )
    value = {
        "data_sha": DATA,
        "evaluator_sha": EVALUATOR,
        "parquet_sha256": PARQUET_SHA,
        "split": "fast",
        "formal_cases": 12,
        "registered_pilots": 2,
        "cases": results,
    }
    save(destination, value)
    seal.write_text(file_sha(destination) + "\n")
    return value
