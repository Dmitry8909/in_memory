box.cfg{
    listen = 3301,
}

math.randomseed(require('clock').time())

local messages = box.schema.space.create('dialog_messages', {
    format = {
        {name = 'from_user', type = 'string'},
        {name = 'to_user', type = 'string'},
        {name = 'text', type = 'string'},
        {name = 'created_at', type = 'string'},
    },
    if_not_exists = true,
})
messages:create_index('primary', {
    type = 'tree',
    parts = {'from_user', 'to_user', 'created_at'},
    if_not_exists = true,
})

local sessions = box.schema.space.create('sessions', {
    format = {
        {name = 'token', type = 'string'},
        {name = 'user_id', type = 'string'},
        {name = 'created_at', type = 'string'},
    },
    if_not_exists = true,
})
sessions:create_index('primary', {
    type = 'hash',
    parts = {'token'},
    if_not_exists = true,
})

local fiber = require('fiber')

local function timestamp()
    local t = require('clock').time()
    local sec = math.floor(t)
    local us = math.floor((t - sec) * 1000000)
    local rnd = math.random(0, 9999)
    return os.date('%Y-%m-%d %H:%M:%S', sec) .. '.' .. string.format('%06d-%04d', us, rnd)
end

function create_session(token, user_id)
    box.space.sessions:insert{token, user_id, os.date('%Y-%m-%d %H:%M:%S')}
    return true
end

function auth_send_message(token, to_user, text)
    local session = box.space.sessions:get(token)
    if not session then
        return nil
    end
    local from_user = session[2]
    local created_at = timestamp()
    box.space.dialog_messages:insert{from_user, to_user, text, created_at}
    return {from_user = from_user, to_user = to_user, text = text, created_at = created_at}
end

function auth_get_dialog(token, other_user)
    local session = box.space.sessions:get(token)
    if not session then
        return nil
    end
    local user1 = session[2]
    local result = {}
    local cnt = 0
    for _, tuple in box.space.dialog_messages.index.primary:pairs({user1, other_user}) do
        table.insert(result, {
            from_user = tuple[1],
            to_user = tuple[2],
            text = tuple[3],
            created_at = tuple[4],
        })
        cnt = cnt + 1
        if cnt % 100 == 0 then
            fiber.yield()
        end
    end
    cnt = 0
    for _, tuple in box.space.dialog_messages.index.primary:pairs({other_user, user1}) do
        table.insert(result, {
            from_user = tuple[1],
            to_user = tuple[2],
            text = tuple[3],
            created_at = tuple[4],
        })
        cnt = cnt + 1
        if cnt % 100 == 0 then
            fiber.yield()
        end
    end
    table.sort(result, function(a, b) return a.created_at < b.created_at end)
    return result
end
