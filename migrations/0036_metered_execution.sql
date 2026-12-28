-- 认领不代表执行。发出计量工作后，进程消失时原预留仍需独立核实。
ALTER TABLE runtime.attempt ADD COLUMN dispatched_at timestamptz;

-- 旧版未结束的计量尝试没有执行起点证据。不得把缺少记录解释为未发生。
UPDATE runtime.attempt a SET outcome='interrupted', finished_at=clock_timestamp()
WHERE a.finished_at IS NULL
  AND EXISTS (SELECT FROM runtime.usage u WHERE u.work_id=a.id AND u.actual IS NULL);
