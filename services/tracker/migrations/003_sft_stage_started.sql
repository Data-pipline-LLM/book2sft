UPDATE ops_stages AS stage
SET started = first_attempt.started
FROM (
    SELECT job_id, MIN(started) AS started
    FROM ops_attempts
    GROUP BY job_id
) AS first_attempt
WHERE stage.job_id = first_attempt.job_id
  AND stage.name = 'sft'
  AND stage.status = 'completed'
  AND stage.started = stage.ended
  AND first_attempt.started < stage.ended;
