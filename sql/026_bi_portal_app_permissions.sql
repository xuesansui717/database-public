BEGIN;

GRANT USAGE ON SCHEMA app TO rw_app;

GRANT SELECT, INSERT, UPDATE, DELETE
ON TABLE
    app.bi_portal_user,
    app.bi_portal_role,
    app.bi_portal_dashboard,
    app.bi_portal_user_role,
    app.bi_portal_role_dashboard,
    app.bi_portal_audit_log
TO rw_app;

GRANT USAGE, SELECT
ON SEQUENCE app.bi_portal_audit_log_audit_id_seq
TO rw_app;

COMMIT;
