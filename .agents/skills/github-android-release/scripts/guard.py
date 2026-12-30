"""Offline release checks. No HTTP, builds, signing, dispatch or deletion."""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path


class Blocked(Exception):
    pass


def check(ok, reason):
    if not ok:
        raise Blocked(reason)


def number(n, low=0):
    check(type(n) is int and low <= n <= 10**18, "invalid integer or amount")
    return n


def unique(pairs):
    check(len(dict(pairs)) == len(pairs), "duplicate JSON key")
    return dict(pairs)


def read(path):
    return json.loads(Path(path).read_bytes(), object_pairs_hook=unique)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def yes(obj, fields):
    for key in fields.split():
        check(obj[key] is True, "missing proof: " + key)


def fresh(obj):
    check(0 <= time.time() - number(obj["observedAt"], 1) <= 300, "stale/future evidence")


def sha(s):
    check(re.fullmatch("[a-f0-9]{64}", s), "invalid SHA-256")
    return s


def project(p):
    check(re.fullmatch(r"[\w-]+/[\w-][\w.-]*", p["repo"], re.ASCII), "repository")
    number(p["repoId"], 1)
    check(p["visibility"] in ("private", "public"), "visibility")
    check(re.fullmatch(r"[a-zA-Z]\w*(?:\.[a-zA-Z]\w*)+", p["package"], re.ASCII), "package")
    check(p["ota"] in ("required", "none", "unknown"), "OTA policy")
    check(p["retentionDays"] == 1 and type(p["retentionDays"]) is int, "temporary retention")
    if p["cert"] is not None:
        sha(p["cert"])
    for key in ("workflows", "signingNames"):
        check(isinstance(p[key], list) and all(isinstance(s, str) and s for s in p[key]), key)
    return {"config": digest(p), "readyToBuild": False}


def scope(p, e):
    project(p)
    check(e["repo"] == p["repo"] and number(e["repoId"], 1) == p["repoId"], "repository mismatch")
    check(e["config"] == digest(p), "config changed")
    check(re.fullmatch("[a-f0-9]{40}", e["commit"]), "commit")
    check(e["package"] == p["package"], "different product")
    check(type(e["versionName"]) is str and e["versionName"].strip(), "versionName")
    check(number(e["previousCode"]) < number(e["versionCode"], 1) <= 2100000000, "versionCode")
    yes(e, "baselineVerified metadataMatched")
    check(e["trust"] in ("owner", "verified-prior-apk"), "untrusted certificate")
    check(sha(e["cert"]) == (p["cert"] or e["cert"]), "certificate changed")


def budget(p, e):
    scope(p, e)
    fresh(e)
    check(p["ota"] != "unknown", "resolve OTA policy")
    yes(e, "billingConfirmed noPaidUsage lagCovered concurrencyCovered noDuplicate "
           "localChecksPassed signingReady aliasUnambiguous temporaryRetentionChecked")
    check(e["unit"] in ("minutes", "microUSD"), "unknown compute unit")
    check(e["basis"] in ("reported", "estimate"), "unknown budget basis")
    check(e["purpose"] in ("necessary-release", "other"), "unknown purpose")
    check(bool(e["jobs"]) and isinstance(e["jobs"], list), "missing jobs")
    cost = 0
    for job in e["jobs"]:
        yes(job, "standardHosted rateVerified")
        check(job["sku"].strip() and job["runner"].strip(), "unknown runner")
        cost += number(job["copies"], 1) * number(job["minutesMax"], 1) * number(job["unitsPerMinute"], 1)
    total = number(e["included"], 1)
    remaining = number(e["remaining"])
    check(remaining <= total, "remaining exceeds allowance")
    available = remaining - number(e["unreported"]) - number(e["reserved"]) - number(e["margin"], 1)
    for name in ("artifactPool", "cache"):
        pool = e[name]
        yes(pool, "hourlyCostCovered")
        check(number(pool["freeBytes"]) >= number(pool["peakAddedBytes"]) +
              number(pool["reservedBytes"]) + number(pool["marginBytes"], 1), name + " capacity")
    check(available >= cost, "insufficient included compute")
    if available * 100 < total * 15:
        check(e["purpose"] == "necessary-release", "below 15%")
    if available * 100 < total * 5:
        check("ownerApproval" in e, "below 5%, owner approval required for " + digest(e))
        approval = e["ownerApproval"]
        check(approval["for"] == digest({k: v for k, v in e.items() if k != "ownerApproval"}),
              "approval mismatch")
        yes(approval, "explicit")
    return dict(unit=e["unit"], basis=e["basis"], remaining=remaining, available=available,
                upperCost=cost, conservativeAfter=available-cost)


def sdk(*args):
    return subprocess.run(args, check=True, text=True, capture_output=True, timeout=120).stdout.strip()


def apk(p, e, path):
    scope(p, e)
    file = Path(path).resolve(strict=True)
    check(file.is_file() and file.suffix.lower() == ".apk", "expected APK")
    with file.open("rb") as stream:
        check(stream.read(4) == b"PK\x03\x04", "invalid APK header")
        stream.seek(0)
        h = hashlib.file_digest(stream, "sha256").hexdigest()
    with zipfile.ZipFile(file) as z:
        check(len(z.namelist()) == len(set(z.namelist())) and
              z.getinfo("AndroidManifest.xml").file_size > 0 and z.testzip() is None, "APK ZIP")
    sdk("zipalign", "-c", "-P", "16", "4", str(file))
    out = sdk("apksigner", "verify", "--verbose", "--print-certs", str(file))
    certs = re.findall(r"^Signer #\d+ certificate SHA-256 digest:\s*([0-9a-fA-F]+)$", out, re.M)
    dn = re.findall(r"^Signer #\d+ certificate DN: (.+)$", out, re.M)
    check(len(dn) == 1 and "debug" not in dn[0].lower() and
          [c.lower() for c in certs] == [e["cert"]], "debug, ambiguous or unexpected signer")
    for field, expected in (("application-id", p["package"]), ("version-name", e["versionName"]),
                            ("version-code", str(e["versionCode"])), ("debuggable", "false")):
        check(sdk("apkanalyzer", "manifest", field, str(file)) == expected, "APK " + field)
    with file.open("rb") as stream:
        check(hashlib.file_digest(stream, "sha256").hexdigest() == h, "APK changed")
    return dict(sha256=h, size=file.stat().st_size, cert=e["cert"], package=p["package"],
                versionCode=e["versionCode"], versionName=e["versionName"])


def delivery(p, e, path):
    result = apk(p, e, path)
    yes(e, "published releaseMetadataVerified downloaded recipientCanDownload")
    if p["visibility"] == "private" or e["assetPrivate"] is True:
        yes(e, "authenticated")
    check(number(e["httpStatus"]) == 200 and result["sha256"] == sha(e["localSha256"])
          and result["size"] == number(e["assetBytes"], 1), "download or asset mismatch")
    check(type(e["assetPrivate"]) is bool, "asset visibility")
    number(e["releaseId"], 1)
    number(e["assetId"], 1)
    check(p["ota"] != "unknown", "resolve OTA policy")
    if p["ota"] == "required":
        yes(e, "otaVerified")
    return result


def cleanup(p, e, path, approval=None, report=None):
    verified = delivery(p, e, path)
    fresh(e)
    yes(e, "inventoryComplete runCompleted")
    run = number(e["runId"], 1)
    check(e["conclusion"] in ("success", "failure", "cancelled"), "unknown run result")
    items = e["allowlist"]
    check(isinstance(items, list) and 1 <= len(items) <= 25, "invalid plan size")
    keys = set()
    for item in items:
        check(set(item) == set("id kind repoId runId commit name bytes temporary disposable "
                               "diagnosticsReleased protected exclusive necessary".split()), "item fields")
        key = (item["kind"], number(item["id"], 1))
        check(key not in keys and key[0] in ("artifact", "cache"), "duplicate or unsupported id")
        keys.add(key)
        check(number(item["repoId"], 1) == p["repoId"] and number(item["runId"], 1) == run
              and item["commit"] == e["commit"], "wrong origin")
        yes(item, "temporary disposable diagnosticsReleased exclusive")
        check(item["protected"] is False and re.fullmatch(r"[\w.-]+", item["name"], re.ASCII)
              and not re.search("backup|secret|key|diagnos|log|keystore|ota|release|report|snapshot",
                                item["name"], re.I), "protected or ambiguous item")
        if key[0] == "cache":
            yes(item, "necessary")
        number(item["bytes"], 1)
    plan = {"evidence": digest(e), "apk": verified, "runId": run, "repo": p["repo"], "items": items}
    result = dict(plan=plan, planSha256=digest(plan), plannedBytes=sum(x["bytes"] for x in items),
                  mode="dry-run", deletedByScript=0)
    if approval is not None:
        check(approval["plan"] == plan and digest(approval["plan"]) == approval["planSha256"]
              == result["planSha256"], "changed plan")
        yes(approval, "ownerConfirmed liveRechecked")
        result["mode"] = "review-only"
    if report is not None:
        check(approval is not None and report["planSha256"] == result["planSha256"], "wrong report")
        check(len(report["receipts"]) == len(items), "incomplete receipts")
        for receipt, item in zip(report["receipts"], items):
            check(digest(receipt["item"]) == digest(item) and number(receipt["status"]) == 204,
                  "deletion unconfirmed")
            yes(receipt, "absentFromAuthenticatedInventory")
        result.update(mode="report-only", confirmedBytes=result["plannedBytes"], confirmedCount=len(items))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["config", "budget", "apk", "delivery", "cleanup"])
    parser.add_argument("project")
    parser.add_argument("evidence", nargs="?")
    parser.add_argument("--apk")
    parser.add_argument("--approval")
    parser.add_argument("--report")
    a = parser.parse_args()
    p = read(a.project)
    if a.operation == "config":
        return project(p)
    e = read(a.evidence)
    if a.operation == "budget":
        return budget(p, e)
    if a.operation == "cleanup":
        return cleanup(p, e, a.apk, read(a.approval) if a.approval else None,
                       read(a.report) if a.report else None)
    return (apk if a.operation == "apk" else delivery)(p, e, a.apk)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), sort_keys=True))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
        if isinstance(exc, KeyError) and re.fullmatch("[a-zA-Z]+", str(exc.args[0])):
            reason = "missing " + exc.args[0]
        print("BLOCKED: " + reason, file=sys.stderr)
        sys.exit(2)
