"""Check the project join in the reverse E8 receipt without a running CE."""

import sqlite3
import unittest
from pathlib import Path


def project_query(script):
    # Keep the actual joins and predicates from the CE project aggregate.
    target = script.split(">links.target <<'SQL'", 1)[1]
    aggregate = target.split("'projects',(", 1)[1].split("),\n 'release'", 1)[0]
    return "SELECT count(*) FROM projects" + aggregate.split("FROM projects", 1)[1]


class ReverseProjectLinks(unittest.TestCase):
    def setUp(self):
        script = Path(__file__).with_name("reverse") / "relations.sh"
        self.query = project_query(script.read_text())
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        # A project and its parent can have the same ID in their respective tables.
        self.db.executescript("""
            CREATE TABLE projects(id, namespace_id, project_namespace_id, path, organization_id, visibility_level);
            CREATE TABLE namespaces(id, type, path, parent_id, organization_id, visibility_level);
            CREATE TABLE routes(source_type, source_id, namespace_id, path);
            INSERT INTO projects VALUES(42,42,61,'git',11,0);
            INSERT INTO namespaces VALUES(42,'User','owner',NULL,11,20),
                (43,'User','peer',NULL,11,20), (61,'Project','git',42,11,0);
            INSERT INTO routes VALUES('Namespace',42,42,'owner'), ('Project',42,61,'owner/git');
        """)

    def test_namespace_and_route_must_match(self):
        self.assertEqual(self.db.execute(self.query).fetchone(), (1,))
        for change in (
            "UPDATE namespaces SET path='legacy' WHERE id=61",
            "UPDATE namespaces SET parent_id=43 WHERE id=61",
            "UPDATE namespaces SET type='Group' WHERE id=61",
            "UPDATE namespaces SET organization_id=12 WHERE id=61",
            "UPDATE namespaces SET visibility_level=20 WHERE id=61",
            "UPDATE routes SET path='owner/stale' WHERE source_type='Project'",
            "DELETE FROM routes WHERE source_type='Project'",
            "UPDATE projects SET project_namespace_id=43",
        ):
            with self.subTest(change=change):
                self.db.execute(change)
                self.assertEqual(self.db.execute(self.query).fetchone(), (0,))
            self.db.rollback()


if __name__ == "__main__":
    unittest.main()
