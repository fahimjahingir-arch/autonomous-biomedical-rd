-- 0003: record each provider subprocess's process group so a restarted scheduler can terminate
-- model processes orphaned by a hard kill of the previous scheduler.
ALTER TABLE provider_executions ADD COLUMN pgid INTEGER;
