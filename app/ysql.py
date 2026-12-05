"""Use the regular YSQL wire protocol through psql, with no Python DB dependency."""
import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, int):
        return str(value)
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    # Encode data separately from SQL syntax, including for fixture text with quotes and newlines.
    return f"convert_from(decode('{text.encode().hex()}', 'hex'), 'UTF8')"


class YSQL:
    def __init__(self):
        self.env = {"PGHOST": "127.0.0.1", "PGPORT": "15434", "PGUSER": "yugabyte", "PGDATABASE": "yugabyte"}
        self.env.update(os.environ)
        self.env.setdefault("PGCONNECT_TIMEOUT", "5")
        self.version = self.query("SELECT version();")
        if "-YB-" not in self.version:
            raise RuntimeError("The spike requires an actual YugabyteDB YSQL instance")
        self.query((ROOT / "schema.sql").read_text())

    def query(self, sql):
        result = subprocess.run(["psql", "-XqAt", "-w", "-v", "ON_ERROR_STOP=1"], input=sql,
                                env=self.env, text=True, capture_output=True, timeout=25)
        if result.returncode:
            raise RuntimeError(result.stderr.strip())
        return result.stdout.strip()

    def insert(self, table, *, if_absent=False, **values):
        data = [literal(value) for value in values.values()]
        types = {"outage": "jsonb", "evidence": "jsonb", "approval": "jsonb", "decided_at": "time"}
        args = [item + ("::" + types[col] if col in types else "") for col, item in zip(values, data)]
        conflict = " ON CONFLICT DO NOTHING" if if_absent else ""
        self.query(f"INSERT INTO access_handoff.{table} ({', '.join(values)}) VALUES ({', '.join(args)}){conflict};")

    def hold_west(self, run):
        self.query(f"UPDATE access_handoff.run SET west_state = 'HELD' WHERE id = {literal(run)};")

    def publish(self, run):
        return self.query(f"SELECT access_handoff.publish_east({literal(run)});") == "t"

    def snapshot(self, run):
        key = literal(run)
        statement = f"""
            SELECT json_build_object(
                'run', (SELECT row_to_json(r) FROM access_handoff.run r WHERE id = {key}),
                'decisions', (SELECT json_agg(d ORDER BY decision_id, scenario) FROM access_handoff.decision d WHERE run_id = {key}),
                'documents', (SELECT json_agg(a ORDER BY decision_id, scenario, kind) FROM access_handoff.document a WHERE run_id = {key})
            );
        """
        return json.loads(self.query(statement))
