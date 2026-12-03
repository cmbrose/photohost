"""The native gate uses the same suite definition and byte-level key format as PowerShell."""

import hashlib
import json
import re
from pathlib import Path


def configuration():
    return json.loads(Path(__file__).with_name("verify-suites.json").read_text(encoding="utf-8"))


def suite_keys(listing, image_ids, config=None):
    config = config or configuration()
    runners = {path.lower() for path in config["runner"]}
    keys = {}
    for name, suite in config["suites"].items():
        inputs = []
        for line in listing.splitlines():
            path = line.split("\t", 1)[1]
            used = (re.search(suite["Include"], path, re.I) is not None if "Include" in suite
                    else re.search(suite["Exclude"], path, re.I) is None)
            if path.lower() in runners or used:
                inputs.append(line)
        images = [image_ids[suite["Image"]]]
        if "CompilerImage" in suite:
            images.append(image_ids[suite["CompilerImage"]])
        text = name + "\n" + "\n".join(images) + "\n" + "\n".join(inputs)
        keys[name] = hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
    return keys
