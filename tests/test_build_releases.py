"""Exercise release decisions end-to-end with fake git/docker; no builds or traffic."""
from __future__ import annotations
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/build-releases.sh"
IMAGE = "ghcr.io/clsferguson/shadcn-mcp-docker"

FAKE = r"""
import json, os, sys
from pathlib import Path
cfg=json.loads(os.environ["SCENARIO"])
state_path=Path(os.environ["STATE"])
state=json.loads(state_path.read_text())
cmd=Path(sys.argv[0]).name
a=sys.argv[1:]
with open(os.environ["CALLS"], "a") as f:
    f.write(json.dumps([cmd,*a])+chr(10))
def fail(msg):
    print(msg,file=sys.stderr)
    sys.exit(1)
def save():
    state_path.write_text(json.dumps(state))
def version(ref):
    return ref.rsplit(":",1)[1]
if cmd == "git":
    if a[0]=="ls-remote":
        for tag in cfg["tags"]:
            print("a"*40 + " refs/tags/v"+tag)
    elif a[0]=="clone":
        tag=a[a.index("--branch")+1][1:]
        if cfg.get("clone_failure")==tag: fail("clone failed")
        dst=Path(a[-1]);dst.mkdir()
        versions=cfg.get("versions",{}).get(tag,[tag,tag,tag])
        (dst/"package.json").write_text(json.dumps({"version":versions[0]}))
        (dst/"package-lock.json").write_text(json.dumps({"version":versions[1],"packages":{"":{"version":versions[2]}}}))
    elif a[0]=="-C":
        print("a"*40)
    else: fail("unexpected git command")
elif cmd=="docker":
    if a[:2]==["manifest","inspect"]:
        tag=version(a[-1])
        if cfg.get("registry_failure")==tag: fail("unauthorized")
        if tag not in state: fail("no such manifest: fixture")
        print(json.dumps({"fixture_digest":state[tag]}))
    elif a[0]=="build":
        tag=version(a[a.index("-t")+1])
        if cfg.get("build_failure")==tag: fail("build failed")
    elif a[0]=="run":
        if "-d" in a: print("fixture-container")
    elif a[0]=="exec":
        if cfg.get("smoke_failure") and "MCP initialize" in a[-1]: fail("smoke failed")
    elif a[0]=="push":
        tag=version(a[-1])
        if tag=="latest": state[tag]=state["candidate"]
        else: state[tag]=tag
        save()
    elif a[0]=="tag":
        state["candidate"]=state[version(a[1])]
        save()
    elif a[:2]==["image","inspect"]:
        print(state["latest"])
    elif a[0] in ("login","logout","pull","rm","logs"):
        pass
    else: fail("unexpected docker command")
"""

class ReleaseTests(unittest.TestCase):
    def run_case(self, tags, *, versions=None, published=None, publish=True, **extra):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            bindir=base/"bin";bindir.mkdir()
            for name in ("git","docker"):
                f=bindir/name
                f.write_text("#!"+sys.executable+"\n"+FAKE)
                f.chmod(0o700)
            state=base/"state.json";state.write_text(json.dumps(published or {}))
            calls=base/"calls";calls.touch()
            env={**os.environ,"PATH":str(bindir)+os.pathsep+os.environ["PATH"],
                "SCENARIO":json.dumps(dict(tags=tags,versions=versions or {},**extra)),
                "STATE":str(state),"CALLS":str(calls),"RUNNER_TEMP":str(base),
                "GITHUB_ACTOR":"fixture","GITHUB_REPOSITORY":"clsferguson/shadcn-mcp-docker",
                "GHCR_TOKEN":"fixture-only","PUBLISH":str(publish).lower()}
            proc=subprocess.run(["bash",str(SCRIPT)],env=env,text=True,capture_output=True,timeout=15)
            commands=[json.loads(line) for line in calls.read_text().splitlines()]
            return proc, json.loads(state.read_text()), commands

    def test_bad_old_tag_does_not_block_valid_new_tag(self):
        proc,state,commands=self.run_case(["3.0.0","3.0.1","3.0.2"],
            versions={"3.0.1":["3.0.0"]*3},published={"3.0.0":"3.0.0","latest":"3.0.0"})
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertIn("Skipping upstream v3.0.1",proc.stdout)
        self.assertNotIn("3.0.1",state)
        self.assertEqual(state["latest"],"3.0.2")
        self.assertFalse(any(c[:2]==["docker","build"] and IMAGE+":3.0.1" in c for c in commands))

    def test_only_bad_newest_leaves_latest(self):
        proc,state,commands=self.run_case(["3.0.0","3.0.1"],
            versions={"3.0.1":["3.0.0"]*3},published={"3.0.0":"3.0.0","latest":"3.0.0"})
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertEqual(state["latest"],"3.0.0")
        self.assertFalse(any(c[:2]==["docker","push"] for c in commands))

    def test_bad_only_no_promotion(self):
        proc,state,commands=self.run_case(["3.0.1"],versions={"3.0.1":["3.0.0"]*3})
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertNotIn("latest",state)

    def test_manual_test_is_strict_and_checks_lock(self):
        proc,state,commands=self.run_case(["3.0.0","3.0.1"],
            versions={"3.0.1":["3.0.1","3.0.0","3.0.0"]},publish=False)
        self.assertNotEqual(proc.returncode,0)
        self.assertFalse(any(c[:2] in (["docker","build"],["docker","push"]) for c in commands))

    def test_manual_test_builds_only_latest_without_push(self):
        proc,state,commands=self.run_case(["3.0.0","3.0.2"],publish=False)
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertTrue(any(c[:2]==["docker","build"] and IMAGE+":3.0.2" in c for c in commands))
        self.assertFalse(any(c[:2]==["docker","push"] for c in commands))

    def test_real_build_or_clone_or_smoke_failure_not_skipped(self):
        for failure in ({"build_failure":"3.0.2"},{"clone_failure":"3.0.2"},{"smoke_failure":True}):
            with self.subTest(failure=failure):
                proc,state,_=self.run_case(["3.0.2"],published={"latest":"3.0.0"},**failure)
                self.assertNotEqual(proc.returncode,0)
                self.assertEqual(state["latest"],"3.0.0")

    def test_registry_error_not_missing(self):
        proc,state,commands=self.run_case(["3.0.2"],registry_failure="3.0.2",published={"latest":"3.0.0"})
        self.assertNotEqual(proc.returncode,0)
        self.assertFalse(any(c[:2]==["docker","build"] for c in commands))

    def test_retry_prior_immutable_publication_repairs_latest(self):
        proc,state,_=self.run_case(["3.0.0","3.0.2"],published={"3.0.0":"3.0.0","3.0.2":"3.0.2","latest":"3.0.0"})
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertEqual(state["latest"],"3.0.2")

    def test_never_downgrade_latest(self):
        proc,state,commands=self.run_case(["3.0.0","3.0.1"],versions={"3.0.1":["3.0.0"]*3},
            published={"3.0.0":"3.0.0","latest":"3.0.2"})
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertEqual(state["latest"],"3.0.2")
        self.assertFalse(any(c[:2]==["docker","push"] for c in commands))

if __name__ == "__main__":
    unittest.main()
