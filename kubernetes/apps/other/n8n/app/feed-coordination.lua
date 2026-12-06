-- All keys must be constructed and validated by the localhost helper.
local operation = ARGV[1]
local owner = ARGV[2]
local function reply(value) return cjson.encode(value) end
local function owns()
  return redis.call('GET', KEYS[1]) == owner
end
local function now()
  local t = redis.call('TIME')
  return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

if operation == 'acquire' then
  local acquired = redis.call('SET', KEYS[1], owner, 'NX', 'PX', ARGV[3])
  return reply({ acquired = acquired ~= false })
elseif operation == 'renew' then
  if not owns() then return reply({ renewed = false }) end
  redis.call('PEXPIRE', KEYS[1], ARGV[3])
  return reply({ renewed = true })
elseif operation == 'release' then
  if not owns() then return reply({ released = false }) end
  redis.call('DEL', KEYS[1])
  return reply({ released = true })
elseif operation == 'publish' then
  if not owns() then return reply({ published = false, reason = 'lease_lost' }) end
  local generation = redis.call('GET', KEYS[2])
  if not generation or generation ~= ARGV[3] then
    return reply({ published = false, reason = 'generation_changed' })
  end
  local total, completed, failed = tonumber(ARGV[6]), tonumber(ARGV[7]), tonumber(ARGV[8])
  if not total or not completed or not failed or completed ~= total or failed ~= 0 then
    return reply({ published = false, reason = 'incomplete' })
  end
  local generationTtl = redis.call('PTTL', KEYS[2])
  if generationTtl == -2 then return reply({ published = false, reason = 'generation_changed' }) end
  local minimumTtl = tonumber(ARGV[5]) + 60000
  if generationTtl >= 0 and generationTtl < minimumTtl then
    redis.call('PEXPIRE', KEYS[2], minimumTtl)
  end
  redis.call('SET', KEYS[3], cjson.encode({ candidateId = ARGV[4], generation = generation }), 'PX', ARGV[5])
  local raw = redis.pcall('GET', KEYS[4])
  if type(raw) == 'string' then
    local valid, progress = pcall(cjson.decode, raw)
    if valid and type(progress) == 'table' and progress.status == 'active' then
      progress.status = 'completed'
      progress.articlesTotal = total
      progress.articlesCompleted = completed
      progress.articlesFailed = failed
      progress.completedAt = ARGV[9]
      progress.updatedAt = ARGV[9]
      progress.updatedAtMs = now()
      redis.pcall('SET', KEYS[4], cjson.encode(progress), 'EX', 21600)
      redis.pcall('SET', KEYS[5], '1', 'EX', 21600)
      redis.pcall('EXPIRE', KEYS[6], 21600)
    end
  end
  return reply({ published = true })
elseif operation == 'read' then
  local pointer = redis.call('GET', KEYS[3])
  local generation = redis.call('GET', KEYS[2])
  if not pointer or not generation then return reply({ found = false }) end
  local decoded = cjson.decode(pointer)
  if decoded.generation ~= generation then return reply({ found = false }) end
  return reply({ found = true, candidateId = decoded.candidateId, generation = generation })
elseif operation == 'progress_init' then
  if not owns() then return reply({ updated = false, reason = 'lease_lost' }) end
  if redis.call('EXISTS', KEYS[4]) == 1 then
    return reply({ updated = false, reason = 'already_initialized' })
  end
  local data = { workflowKey = ARGV[3], runId = ARGV[4], owner = owner, status = 'active',
    articlesTotal = tonumber(ARGV[5]), articlesCompleted = 0, articlesFailed = 0,
    startedAt = ARGV[6], updatedAt = ARGV[6], updatedAtMs = now() }
  redis.call('SET', KEYS[4], cjson.encode(data), 'EX', 3600)
  redis.call('SET', KEYS[5], '1', 'EX', 3600)
  return reply({ updated = true, progress = data })
elseif operation == 'progress_abort' then
  local raw = redis.call('GET', KEYS[4])
  if not raw then return reply({ updated = false, reason = 'not_initialized' }) end
  local data = cjson.decode(raw)
  if data.owner ~= owner then return reply({ updated = false, reason = 'owner_mismatch' }) end
  if data.status ~= 'active' then return reply({ updated = false, reason = 'terminal' }) end
  local total, completed, failed = tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6])
  if ARGV[4] ~= '' then
    if not total or total ~= data.articlesTotal or not completed or completed < 0 or completed > total
        or not failed or failed < 0 or failed > completed then
      return reply({ updated = false, reason = 'invalid_counts' })
    end
    data.articlesCompleted = completed
    data.articlesFailed = failed
  end
  data.status = 'failed'
  data.error = ARGV[3]
  data.countsPartial = ARGV[4] == ''
  data.completedAt = ARGV[7]
  data.updatedAt = ARGV[7]
  data.updatedAtMs = now()
  redis.call('SET', KEYS[4], cjson.encode(data), 'EX', 21600)
  redis.call('SET', KEYS[5], '1', 'EX', 21600)
  if redis.call('EXISTS', KEYS[6]) == 1 then redis.call('EXPIRE', KEYS[6], 21600) end
  return reply({ updated = true, progress = data })
elseif operation == 'progress_item' or operation == 'progress_finish' then
  if not owns() then return reply({ updated = false, reason = 'lease_lost' }) end
  local raw = redis.call('GET', KEYS[4])
  if not raw then return reply({ updated = false, reason = 'not_initialized' }) end
  local data = cjson.decode(raw)
  if data.status ~= 'active' then return reply({ updated = false, reason = 'terminal' }) end
  local ttl = 3600
  if operation == 'progress_item' then
    if redis.call('HEXISTS', KEYS[6], ARGV[3]) == 1 then
      return reply({ updated = false, reason = 'duplicate' })
    end
    if data.articlesCompleted >= data.articlesTotal then
      return reply({ updated = false, reason = 'total_exceeded' })
    end
    redis.call('HSET', KEYS[6], ARGV[3], '1')
    data.articlesCompleted = data.articlesCompleted + 1
    if ARGV[4] == 'failed' then data.articlesFailed = data.articlesFailed + 1 end
    data.updatedAt = ARGV[5]
  else
    local total, completed, failed = tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6])
    if not total or total ~= data.articlesTotal or not completed or completed < 0 or completed > total
        or not failed or failed < 0 or failed > completed then
      return reply({ updated = false, reason = 'invalid_counts' })
    end
    data.status = ARGV[3]
    data.articlesCompleted = completed
    data.articlesFailed = failed
    data.completedAt = ARGV[7]
    data.updatedAt = ARGV[7]
    ttl = 21600
  end
  data.updatedAtMs = now()
  redis.call('SET', KEYS[4], cjson.encode(data), 'EX', ttl)
  redis.call('SET', KEYS[5], '1', 'EX', ttl)
  if redis.call('EXISTS', KEYS[6]) == 1 then redis.call('EXPIRE', KEYS[6], ttl) end
  return reply({ updated = true, progress = data })
end
return reply({ error = 'unsupported_operation' })
