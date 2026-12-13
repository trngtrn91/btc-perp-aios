from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestAdvisorOpsHygiene(unittest.TestCase):
    def test_paper_daemon_scripts_run_all_playbooks_and_wallclock_4h(self) -> None:
        ps1 = (REPO_ROOT / "scripts" / "run-paper-daemon.ps1").read_text(encoding="utf-8")
        self.assertIn("engine.execution.paper_loop --all-playbooks", ps1)
        self.assertNotIn("Start-Sleep -Seconds 14400", ps1)
        self.assertIn("AddMinutes(5)", ps1)

        dockerfile_engine = (REPO_ROOT / "deploy" / "Dockerfile.engine").read_text(encoding="utf-8")
        self.assertGreaterEqual(
            dockerfile_engine.count("engine.execution.paper_loop --all-playbooks"),
            2,
        )

    def test_docker_compose_includes_advisor_and_rw_web_data_mount(self) -> None:
        dockerfile_advisor = REPO_ROOT / "deploy" / "Dockerfile.advisor"
        self.assertTrue(dockerfile_advisor.is_file())
        adv_txt = dockerfile_advisor.read_text(encoding="utf-8")
        self.assertIn("python -m advisor.cli daemon", adv_txt)
        self.assertIn("telethon", adv_txt)

        compose = (REPO_ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("advisor:", compose)
        self.assertIn("Dockerfile.advisor", compose)
        self.assertNotIn("../data:/app/data:ro", compose)
        self.assertIn("../data:/app/data", compose)

    def test_gitignore_and_ci_workflow_present(self) -> None:
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("*.session", gitignore)
        self.assertIn("*.patch", gitignore)

        ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        self.assertTrue(ci_path.is_file())
        ci_txt = ci_path.read_text(encoding="utf-8")
        self.assertIn("python -m unittest discover -s tests -v", ci_txt)
        self.assertIn("npm run lint", ci_txt)
        self.assertIn("node --test tests/advisorDb.test.mjs", ci_txt)

    def test_web_api_routes_use_shared_project_root(self) -> None:
        for rel in (
            "web/src/app/api/positioning/route.ts",
            "web/src/app/api/backtest/route.ts",
        ):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn('from "@/lib/advisorDb"', src)
            self.assertNotIn('path.resolve(process.cwd(), "..")', src)

    def test_macro_calendar_preserves_2026_and_extends_through_2027_q2(self) -> None:
        data = json.loads((REPO_ROOT / "config" / "macro_calendar.json").read_text(encoding="utf-8"))
        events = data.get("events", [])
        timestamps = [str(ev["timestamp_utc"]) for ev in events]
        self.assertIn("2026-12-16T19:00:00Z", timestamps)
        max_dt = max(datetime.fromisoformat(ts.replace("Z", "+00:00")) for ts in timestamps)
        self.assertGreaterEqual(max_dt, datetime(2027, 6, 1, tzinfo=timezone.utc))

    def test_advisor_config_defaults_and_env_overrides(self) -> None:
        from advisor.config import load_config

        cfg_default = load_config(env={})
        self.assertTrue(cfg_default.auto_pyramid)
        self.assertEqual(cfg_default.paper_heartbeat_max_age_min, 270)

        cfg_custom = load_config(
            env={
                "ADVISOR_AUTO_PYRAMID": "false",
                "ADVISOR_PAPER_HEARTBEAT_MAX_AGE_MIN": "30",
            }
        )
        self.assertFalse(cfg_custom.auto_pyramid)
        self.assertEqual(cfg_custom.paper_heartbeat_max_age_min, 60)

        cli_src = (REPO_ROOT / "advisor" / "cli.py").read_text(encoding="utf-8")
        self.assertIn("heartbeat_max_age_min=config.paper_heartbeat_max_age_min", cli_src)
        self.assertIn("funding_fetcher=default_funding_fetcher", cli_src)
        self.assertIn("auto_pyramid=config.auto_pyramid", cli_src)

    def test_advisor_db_checkpoint_wal_and_calendar_coverage_days(self) -> None:
        import tempfile
        from advisor.market_context import MarketContextProvider
        from advisor.storage import AdvisorDB

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                res = db.checkpoint_wal("TRUNCATE")
                self.assertEqual(len(res), 3)
            finally:
                db.close()

            cal = root / "cal.json"
            cal.write_text(
                json.dumps(
                    {
                        "blackout_before_min": 60,
                        "blackout_after_min": 30,
                        "caution_before_min": 240,
                        "events": [
                            {
                                "name": "Test FOMC",
                                "region": "US",
                                "impact": "TIER_1",
                                "timestamp_utc": "2027-01-20T19:00:00Z",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            prov = MarketContextProvider(cal)
            days_left, max_date = prov.calendar_coverage_days(
                now_utc=datetime(2027, 1, 10, 19, 0, tzinfo=timezone.utc)
            )
            self.assertAlmostEqual(float(days_left or 0.0), 10.0, places=2)
            self.assertEqual(max_date, "2027-01-20")


if __name__ == "__main__":
    unittest.main()
