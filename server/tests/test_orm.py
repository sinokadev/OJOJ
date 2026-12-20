"""Tests for the SQLAlchemy 2.0 ORM layer (models, relationships, cascades, transactions, migrations)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sqlalchemy import func, select

from oj import config, db, security
from oj.models import BoardPost, BoardPostLike, Judging, JudgingRun, Problem, SchemaMigration, Submission, User


class OrmLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self._orig = (
            config.DATA_DIR,
            config.DB_PATH,
            config.TESTCASE_DIR,
            config.ASSETS_DIR,
            config.CONFIG_FILE,
        )
        config.DATA_DIR = self.tmp
        config.DB_PATH = self.tmp / "orm_test.sqlite3"
        config.TESTCASE_DIR = self.tmp / "testcases"
        config.ASSETS_DIR = self.tmp / "assets"
        config.CONFIG_FILE = self.tmp / "config.toml"

    def tearDown(self) -> None:
        db.reset_engine()
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.TESTCASE_DIR,
            config.ASSETS_DIR,
            config.CONFIG_FILE,
        ) = self._orig
        self._tmpdir.cleanup()

    def test_init_db_seeds_models_and_runs_migrations_idempotently(self) -> None:
        applied1 = db.init_db()
        self.assertTrue(len(applied1) >= 10)
        applied2 = db.init_db()
        self.assertEqual(applied2, [])

        session = db.open_session()
        try:
            probs = list(session.scalars(select(Problem).order_by(Problem.id)))
            self.assertGreaterEqual(len(probs), 2)
            self.assertEqual(probs[0].id, config.FIRST_PROBLEM_ID)
            self.assertEqual(probs[0].title, "A+B")
            self.assertEqual(len(probs[0].testcases), 5)

            mig_versions = set(session.scalars(select(SchemaMigration.version)))
            self.assertIn("010", mig_versions)
        finally:
            session.close()

    def test_relationships_cascades_and_nested_transaction_rollback(self) -> None:
        db.init_db()
        session = db.open_session()
        try:
            ts = db.now()
            with db.transaction(session):
                u = User(username="ormuser", password_hash=security.hash_password("Pass1234!"), is_admin=0, created_at=ts)
                p = Problem(id=2500, title="ORM Test", created_at=ts, updated_at=ts)
                session.add_all([u, p])
                session.flush()

                sub = Submission(
                    problem_id=p.id, user_id=u.id, language="python3", source="print(1)",
                    code_length=8, result="AC", submitted_at=ts,
                )
                post = BoardPost(
                    board="FREE", user_id=u.id, title="ORM 글", content="본문",
                    problem_id=p.id, is_pinned=0, created_at=ts, updated_at=ts,
                )
                session.add_all([sub, post])
                session.flush()

                j = Judging(submission_id=sub.id, judgehost="jh1", started_at=ts, valid=1)
                session.add(j)
                session.flush()
                session.add(JudgingRun(judging_id=j.id, testcase_id=1, runresult="correct", created_at=ts))
                session.add(BoardPostLike(post_id=post.id, user_id=u.id, created_at=ts))

                # Nested transaction rollback must leave outer writes intact
                try:
                    with db.transaction(session):
                        session.add(Problem(id=2501, title="Rolled Back", created_at=ts, updated_at=ts))
                        session.flush()
                        raise RuntimeError("abort nested")
                except RuntimeError:
                    pass

            self.assertIsNone(session.get(Problem, 2501))
            p_loaded = session.get(Problem, 2500)
            assert p_loaded is not None
            self.assertEqual(len(p_loaded.submissions), 1)
            self.assertEqual(len(p_loaded.board_posts), 1)

            post_id = p_loaded.board_posts[0].id

            # Deleting problem cascades to submissions/judgings/runs and sets board_post.problem_id = NULL
            with db.transaction(session):
                session.delete(p_loaded)

            self.assertEqual(session.scalar(select(func.count(Submission.id)).where(Submission.problem_id == 2500)), 0)
            self.assertEqual(session.scalar(select(func.count(Judging.id))), 0)
            self.assertEqual(session.scalar(select(func.count(JudgingRun.id))), 0)

            surviving_post = session.get(BoardPost, post_id)
            assert surviving_post is not None
            self.assertIsNone(surviving_post.problem_id)
            self.assertEqual(len(surviving_post.likes), 1)
        finally:
            session.close()


if __name__ == "__main__":
    unittest.main()
