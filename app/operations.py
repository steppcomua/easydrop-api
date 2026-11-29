from .logs import event


WORKER_HEARTBEAT_SECONDS = 45


async def worker_alive(conn) -> bool:
    result = await conn.execute("""
        SELECT EXISTS (
            SELECT 1 FROM procrastinate_workers
            WHERE last_heartbeat >= now() - make_interval(secs => %s)
        ) AS alive
    """, (WORKER_HEARTBEAT_SECONDS,))
    return (await result.fetchone())["alive"]


async def recover_stalled_jobs(pool, manager) -> int:
    async with pool.connection() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(846482140)")
        if await worker_alive(conn):
            raise SystemExit("A worker has a recent heartbeat. Stop all workers before recovering jobs.")
        jobs = await manager.get_stalled_jobs(seconds_since_heartbeat=WORKER_HEARTBEAT_SECONDS)
        for job in jobs:
            await manager.retry_job(job)
            result = await conn.execute("SELECT status FROM procrastinate_jobs WHERE id = %s", (job.id,))
            event("stalled_job_recovered", queue_job_id=job.id, task=job.task_name,
                  queue_status=(await result.fetchone())["status"])
        return len(jobs)
