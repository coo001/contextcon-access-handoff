CREATE SCHEMA IF NOT EXISTS access_handoff;

CREATE TABLE IF NOT EXISTS access_handoff.run (
    id text PRIMARY KEY,
    datapack_id text NOT NULL,
    opened_at timestamptz NOT NULL DEFAULT now(),
    west_state text NOT NULL CHECK (west_state IN ('READY', 'HELD')),
    east_state text NOT NULL CHECK (east_state IN ('PENDING', 'READY')),
    outage jsonb NOT NULL,
    CHECK (east_state <> 'READY' OR west_state = 'HELD')
);

CREATE TABLE IF NOT EXISTS access_handoff.decision (
    run_id text REFERENCES access_handoff.run(id),
    decision_id text NOT NULL,
    scenario text NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('APPROVED', 'HELD', 'REJECTED')),
    route text NOT NULL,
    route_version integer CHECK (route_version > 0),
    decided_at time NOT NULL,
    evidence jsonb NOT NULL,
    approval jsonb,
    memory_id text,
    knowledge_id text,
    conversation_id text NOT NULL,
    PRIMARY KEY (run_id, decision_id, scenario),
    CHECK (outcome <> 'APPROVED' OR approval IS NOT NULL),
    CHECK (approval IS NULL OR outcome = 'APPROVED')
);

CREATE TABLE IF NOT EXISTS access_handoff.document (
    run_id text NOT NULL,
    decision_id text NOT NULL,
    scenario text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('guest-notice', 'staff-briefing')),
    route_version integer NOT NULL CHECK (route_version > 0),
    body text NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    artifact_id text NOT NULL,
    conversation_id text NOT NULL,
    PRIMARY KEY (run_id, decision_id, scenario, kind),
    FOREIGN KEY (run_id, decision_id, scenario) REFERENCES access_handoff.decision
);

-- Take the row lock before checking the pair and flipping publication state.
CREATE OR REPLACE FUNCTION access_handoff.publish_east(p_run text) RETURNS boolean
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM access_handoff.run WHERE id = p_run FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM access_handoff.decision AS d
        JOIN access_handoff.document AS doc USING (run_id, decision_id, scenario)
        WHERE d.run_id = p_run AND d.decision_id = 'D-07' AND d.scenario = 'handoff'
            AND d.outcome = 'APPROVED' AND d.route = 'East entrance'
            AND d.route_version = doc.route_version
        GROUP BY d.run_id
        HAVING count(*) = 2
    ) THEN
        RETURN false;
    END IF;
    UPDATE access_handoff.run SET east_state = 'READY'
    WHERE id = p_run AND west_state = 'HELD' AND east_state = 'PENDING';
    RETURN FOUND OR EXISTS (
        SELECT 1 FROM access_handoff.run WHERE id = p_run AND east_state = 'READY'
    );
END;
$$;
