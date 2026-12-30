"""Synthetic fixtures only. Mock SDK output explicitly. No network."""
import copy
import json
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import guard as g


def fixture():
    p = dict(repo="example/demo", repoId=7, package="org.demo", visibility="private",
             cert="a"*64, ota="required", retentionDays=1, workflows=["android.yml"],
             signingNames=[], version="1.0.0")
    pool = dict(freeBytes=500, peakAddedBytes=200, reservedBytes=100, marginBytes=10,
                hourlyCostCovered=True)
    job = dict(sku="synthetic", runner="example", unitsPerMinute=2, minutesMax=2, copies=2,
               standardHosted=True, rateVerified=True)
    item = dict(kind="artifact", id=31, name="tmp-apk", bytes=120, temporary=True,
                exclusive=True, protected=False, disposable=True, diagnosticsReleased=True,
                necessary=False, runId=12, repoId=7, commit="c"*40)
    e = dict(repo=p["repo"], repoId=7, config=g.digest(p), package=p["package"], cert=p["cert"],
             trust="owner", baselineVerified=True, metadataMatched=True, commit=item["commit"],
             previousCode=10, versionCode=11, versionName="1.1", observedAt=int(time.time()),
             billingConfirmed=True, noPaidUsage=True, lagCovered=True, concurrencyCovered=True,
             noDuplicate=True, localChecksPassed=True, signingReady=True, aliasUnambiguous=True,
             temporaryRetentionChecked=True, unit="microUSD", basis="reported", jobs=[job],
             purpose="necessary-release", included=1000, remaining=200, unreported=10, reserved=10,
             margin=10, artifactPool=pool, cache=pool.copy(), published=True,
             releaseMetadataVerified=True, downloaded=True, recipientCanDownload=True,
             authenticated=True, httpStatus=200, releaseId=3, assetId=4, assetPrivate=True,
             otaVerified=True, inventoryComplete=True, runCompleted=True, runId=12,
             conclusion="success", allowlist=[item])
    return p, e


class Safety(unittest.TestCase):
    def setUp(self):
        self.p, self.e = fixture()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.apk = self.root / "sample.apk"
        with zipfile.ZipFile(self.apk, "w") as z:
            z.writestr("AndroidManifest.xml", b"fixture")
        self.e.update(localSha256=g.hashlib.sha256(self.apk.read_bytes()).hexdigest(),
                      assetBytes=self.apk.stat().st_size)
        self.signer = "Signer #1 certificate DN: CN=Fixture\nSigner #1 certificate SHA-256 digest: " + self.p["cert"]
        self.sdk = {"application-id": "org.demo", "version-name": "1.1",
                    "version-code": "11", "debuggable": "false"}
        mock = patch.object(g, "sdk", self.fake)
        mock.start()
        self.addCleanup(mock.stop)

    def fake(self, tool, *args):
        return {"apksigner": self.signer, "zipalign": "", "apkanalyzer": self.sdk.get(args[1])}[tool]

    def test_cli(self):
        paths = [self.root / x for x in ["p", "e"]]
        for x, v in zip(paths, [self.p, self.e]):
            x.write_text(json.dumps(v))
        cmd = [sys.executable, "-B", g.__file__, "budget", *paths]
        self.assertEqual(json.loads(subprocess.check_output(cmd))["upperCost"], 8)
        paths[1].write_text('{"repo":"ignore","repo":"ignore"}')
        self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 2)

    def test_limits(self):
        e = dict(self.e, remaining=180, purpose="other")
        self.assertEqual(g.budget(self.p, e)["available"], 150)
        with self.assertRaises(g.Blocked):
            g.budget(self.p, dict(e, remaining=179))
        e = dict(self.e, remaining=80)
        self.assertEqual(g.budget(self.p, e)["available"], 50)
        e["remaining"] = 79
        with self.assertRaises(g.Blocked):
            g.budget(self.p, e)
        e["ownerApproval"] = {"for": g.digest(e), "explicit": True}
        g.budget(self.p, e)
        with self.assertRaises(g.Blocked):
            g.budget(self.p, dict(e, remaining=78))

    def test_blockers(self):
        for k, v in dict(observedAt=1, unit="dollars", jobs=[], included=True, remaining=37,
                         noPaidUsage=False, noDuplicate=False, billingConfirmed="yes",
                         aliasUnambiguous=False, versionCode=10, cert="b"*64,
                         package="org.other", margin=0, signingReady=False,
                         cache=dict(self.e["cache"], freeBytes=0),
                         artifactPool=dict(self.e["cache"], hourlyCostCovered=False)).items():
            with self.subTest(field=k), self.assertRaises(g.Blocked):
                g.budget(self.p, dict(self.e, **{k: v}))

    def test_invalid_binary(self):
        self.apk.write_text("<html>login</html>")
        with self.assertRaises(g.Blocked):
            g.apk(self.p, self.e, self.apk)

    def test_signing(self):
        for signer in [self.signer + "\n" + self.signer, self.signer.replace("Fixture", "Android Debug"),
                       self.signer.replace("a"*64, "b"*64), ""]:
            with self.subTest(signer=signer), patch.object(self, "signer", signer), self.assertRaises(g.Blocked):
                g.apk(self.p, self.e, self.apk)
        for k in self.sdk:
            with patch.dict(self.sdk, {k: "invalid"}), self.assertRaises(g.Blocked):
                g.apk(self.p, self.e, self.apk)

    def test_delivery(self):
        for k, v in dict(httpStatus=404, authenticated=False, downloaded=False, published=False,
                         recipientCanDownload=False, otaVerified=False, localSha256="b"*64,
                         assetBytes=1, runCompleted=False, inventoryComplete=False).items():
            with self.subTest(field=k), self.assertRaises(g.Blocked):
                g.cleanup(self.p, dict(self.e, **{k: v}), self.apk)

    def test_protection(self):
        for k, v in dict(id=True, bytes=-1, name="backup", kind="release", protected=True,
                         exclusive=False, diagnosticsReleased=False, temporary=False,
                         repoId=9, runId=8, commit="a"*40, kindCache="cache").items():
            item = dict(self.e["allowlist"][0], **{("kind" if k == "kindCache" else k): v})
            with self.subTest(field=k), self.assertRaises(g.Blocked):
                g.cleanup(self.p, dict(self.e, allowlist=[item]), self.apk)
        with self.assertRaises(g.Blocked):
            g.cleanup(self.p, dict(self.e, allowlist=self.e["allowlist"]*2), self.apk)

    def test_plan_and_receipts(self):
        for conclusion in ["failure", "cancelled", "success"]:
            e = dict(self.e, conclusion=conclusion)
            plan = g.cleanup(self.p, e, self.apk)
            self.assertEqual(plan["mode"], "dry-run")
            approval = dict(copy.deepcopy(plan), ownerConfirmed=True, liveRechecked=True)
            receipt = dict(item=e["allowlist"][0], status=204, absentFromAuthenticatedInventory=True)
            report = dict(planSha256=plan["planSha256"], receipts=[receipt])
            result = g.cleanup(self.p, e, self.apk, approval, report)
            self.assertEqual((result["confirmedBytes"], result["deletedByScript"]), (120, 0))
            with self.assertRaises(g.Blocked):
                g.cleanup(self.p, e, self.apk, approval, dict(report, receipts=[]))
            approval["plan"]["items"][0]["id"] = 999
            with self.assertRaises(g.Blocked):
                g.cleanup(self.p, e, self.apk, approval)


if __name__ == "__main__":
    unittest.main()
