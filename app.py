import uuid
import json
from datetime import datetime
from flask import Flask, request, jsonify, Response, g
import psycopg2
from psycopg2.extras import RealDictCursor
import tarantool
import os
import time
import logging
from logging import StreamHandler
import sys
import bcrypt
import threading

app = Flask(__name__)

if app.logger.handlers:
    app.logger.handlers.clear()

formatter = logging.Formatter('%(asctime)s %(levelname)s: %(message)s')
handler = StreamHandler(sys.stdout)
handler.setFormatter(formatter)
app.logger.addHandler(handler)
app.logger.setLevel(logging.INFO)
logger = app.logger


def get_db():
    return psycopg2.connect(
        os.environ.get("DATABASE_URL"),
        cursor_factory=RealDictCursor
    )


_tarantool_local = threading.local()

def get_tarantool():
    conn = getattr(_tarantool_local, 'conn', None)
    if conn is None:
        tarantool_url = os.environ.get('TARANTOOL_URL', 'tarantool:3301')
        host, port = tarantool_url.rsplit(':', 1)
        conn = tarantool.connect(host, int(port))
        _tarantool_local.conn = conn
    return conn


@app.before_request
def get_db_connection():
    g.conn = get_db()


@app.teardown_request
def close_db_connection(exception):
    conn = g.pop('conn', None)
    if conn:
        if not conn.closed:
            if exception or conn.get_transaction_status() == 3:
                try:
                    conn.rollback()
                except Exception as e:
                    logger.error(f"Failed to rollback: {e}")
            try:
                conn.close()
            except Exception as e:
                logger.error(f"Failed to close connection: {e}")


def init_db():
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id UUID PRIMARY KEY,
                first_name TEXT,
                second_name TEXT,
                birthdate DATE,
                biography TEXT,
                city TEXT,
                password TEXT
            );
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS posts (
                id UUID PRIMARY KEY,
                author_user_id UUID,
                text TEXT
            );
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS friends (
                user_id UUID,
                friend_id UUID,
                PRIMARY KEY (user_id, friend_id)
            );
        ''')

        cur.execute('''
            CREATE TABLE IF NOT EXISTS sessions (
                token UUID PRIMARY KEY,
                user_id UUID,
                created_at TIMESTAMP DEFAULT NOW()
            );
        ''')
        conn.commit()
        logger.info("✅ Таблицы инициализированы.")
    except Exception as e:
        conn.rollback()
        logger.error(f"Ошибка при инициализации БД: {e}")
        raise
    finally:
        cur.close()
        conn.close()

@app.before_request
def log_request_info():
    g.start_time = time.time()
    logger.info(f"ЗАПРОС: {request.method} {request.full_path or request.path} "
                f"| IP: {request.remote_addr} "
                f"| UA: {request.headers.get('User-Agent', 'N/A')}")


@app.after_request
def log_response_info(response):
    duration = round((time.time() - g.start_time) * 1000, 2)
    logger.info(f"ОТВЕТ: {request.method} {request.path} "
                f"| Статус: {response.status_code} "
                f"| Время: {duration}ms")
    return response

@app.route('/login', methods=['POST'])
def login():
    data = request.get_json()
    user_id = data.get('id')
    password = data.get('password')

    if not user_id or not password:
        return '', 400

    cur = g.conn.cursor()
    try:
        cur.execute("SELECT id, password FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
        cur.close()

        if not user:
            return '', 404

        if not bcrypt.checkpw(password.encode('utf-8'), user['password'].encode('utf-8')):
            return '', 400

        token = str(uuid.uuid4())
        cur = g.conn.cursor()
        cur.execute("INSERT INTO sessions (token, user_id) VALUES (%s, %s)", (token, user_id))
        g.conn.commit()
        cur.close()

        try:
            tnt = get_tarantool()
            tnt.call('create_session', token, user_id)
        except Exception as tnt_err:
            logger.warning(f"Не удалось кешировать сессию в Tarantool: {tnt_err}")

        return jsonify({"token": token}), 200
    except Exception as e:
        g.conn.rollback()
        if 'cur' in locals():
            cur.close()
        logger.error(f"Ошибка входа: {e}")
        return '', 500


@app.route('/user/register', methods=['POST'])
def register():
    data = request.get_json()
    required = ['first_name', 'second_name', 'birthdate', 'biography', 'city', 'password']
    if not data or not all(k in data for k in required):
        return '', 400

    first_name = data['first_name']
    second_name = data['second_name']
    birthdate = data['birthdate']
    biography = data['biography']
    city = data['city']
    password = data['password']

    user_id = str(uuid.uuid4())
    hashed_password = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

    cur = g.conn.cursor()
    try:
        cur.execute('''
            INSERT INTO users (id, first_name, second_name, birthdate, biography, city, password)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        ''', (user_id, first_name, second_name, birthdate, biography, city, hashed_password))
        g.conn.commit()
        return jsonify({"user_id": user_id}), 200
    except psycopg2.IntegrityError:
        g.conn.rollback()
        cur.close()
        logger.warning(f"Попытка регистрации с уже существующим ID: {user_id}")
        return '', 409
    except Exception as e:
        g.conn.rollback()
        cur.close()
        logger.error(f"Ошибка регистрации: {e}")
        return '', 500
    finally:
        if not cur.closed:
            cur.close()


@app.route('/user/get/<user_id>', methods=['GET'])
def get_user(user_id):
    cur = g.conn.cursor()
    try:
        cur.execute('''
            SELECT id, first_name, second_name, birthdate, city, biography
            FROM users WHERE id = %s
        ''', (user_id,))
        user = cur.fetchone()
        cur.close()

        if not user:
            return '', 404

        return jsonify(dict(user)), 200
    except Exception as e:
        cur.close()
        logger.error(f"Ошибка получения пользователя: {e}")
        return '', 500


@app.route('/user/search', methods=['GET'])
def search_users():
    first_name = request.args.get('first_name')
    last_name = request.args.get('last_name')
    limit = int(request.args.get('limit', 10))
    offset = int(request.args.get('offset', 0))

    if not first_name or not last_name:
        return '', 400

    cur = g.conn.cursor()
    try:
        cur.execute('''
            SELECT id, first_name, second_name, birthdate, city
            FROM users
            WHERE first_name ILIKE %s AND second_name ILIKE %s
            LIMIT %s OFFSET %s
        ''', (f'%{first_name}%', f'%{last_name}%', limit, offset))
        users = cur.fetchall()
        cur.close()
        return jsonify([dict(u) for u in users]), 200
    except Exception as e:
        g.conn.rollback()
        cur.close()
        logger.error(f"Ошибка поиска: {e}")
        return '', 500


@app.route('/friend/set/<friend_id>', methods=['PUT'])
def add_friend(friend_id):
    token = request.headers.get('Authorization')
    if not token or not token.startswith('Bearer '):
        return '', 401
    token = token.split(' ')[1]

    cur = g.conn.cursor()
    try:
        cur.execute("SELECT user_id FROM sessions WHERE token = %s", (token,))
        session = cur.fetchone()
        if not session:
            cur.close()
            return '', 401
        current_user_id = session['user_id']

        cur.execute("INSERT INTO friends (user_id, friend_id) VALUES (%s, %s)", (current_user_id, friend_id))
        g.conn.commit()
        cur.close()
        return '', 200
    except psycopg2.IntegrityError:
        g.conn.rollback()
        cur.close()
        return '', 409
    except Exception as e:
        g.conn.rollback()
        cur.close()
        logger.error(f"Ошибка добавления в друзья: {e}")
        return '', 500


@app.route('/friend/delete/<friend_id>', methods=['PUT'])
def delete_friend(friend_id):
    token = request.headers.get('Authorization')
    if not token or not token.startswith('Bearer '):
        return '', 401
    token = token.split(' ')[1]

    cur = g.conn.cursor()
    try:
        cur.execute("SELECT user_id FROM sessions WHERE token = %s", (token,))
        session = cur.fetchone()
        if not session:
            cur.close()
            return '', 401
        current_user_id = session['user_id']

        cur.execute("DELETE FROM friends WHERE user_id = %s AND friend_id = %s", (current_user_id, friend_id))
        g.conn.commit()
        cur.close()
        return '', 200
    except Exception as e:
        g.conn.rollback()
        cur.close()
        logger.error(f"Ошибка удаления из друзей: {e}")
        return '', 500


@app.route('/post/create', methods=['POST'])
def create_post():
    token = request.headers.get('Authorization')
    if not token or not token.startswith('Bearer '):
        return '', 401
    token = token.split(' ')[1]

    cur = g.conn.cursor()
    try:
        cur.execute("SELECT user_id FROM sessions WHERE token = %s", (token,))
        session = cur.fetchone()
        if not session:
            cur.close()
            return '', 401
        author_user_id = session['user_id']

        data = request.get_json()
        if not data or 'text' not in data:
            return '', 400
        text = data['text']

        post_id = str(uuid.uuid4())
        cur.execute("INSERT INTO posts (id, author_user_id, text) VALUES (%s, %s, %s)",
                    (post_id, author_user_id, text))
        g.conn.commit()
        cur.close()
        return Response(post_id, mimetype='text/plain'), 200
    except Exception as e:
        g.conn.rollback()
        cur.close()
        logger.error(f"Ошибка создания поста: {e}")
        return '', 500


@app.route('/post/update', methods=['PUT'])
def update_post():
    token = request.headers.get('Authorization')
    if not token or not token.startswith('Bearer '):
        return '', 401
    token = token.split(' ')[1]

    cur = g.conn.cursor()
    try:
        cur.execute("SELECT user_id FROM sessions WHERE token = %s", (token,))
        session = cur.fetchone()
        if not session:
            cur.close()
            return '', 401
        current_user_id = session['user_id']

        data = request.get_json()
        if not data or 'id' not in data or 'text' not in data:
            return '', 400
        post_id = data['id']
        new_text = data['text']

        cur.execute("UPDATE posts SET text = %s WHERE id = %s AND author_user_id = %s",
                    (new_text, post_id, current_user_id))
        if cur.rowcount == 0:
            g.conn.rollback()
            cur.close()
            return '', 404
        g.conn.commit()
        cur.close()
        return '', 200
    except Exception as e:
        g.conn.rollback()
        cur.close()
        logger.error(f"Ошибка обновления поста: {e}")
        return '', 500


@app.route('/post/delete/<post_id>', methods=['PUT'])
def delete_post(post_id):
    token = request.headers.get('Authorization')
    if not token or not token.startswith('Bearer '):
        return '', 401
    token = token.split(' ')[1]

    cur = g.conn.cursor()
    try:
        cur.execute("SELECT user_id FROM sessions WHERE token = %s", (token,))
        session = cur.fetchone()
        if not session:
            cur.close()
            return '', 401
        current_user_id = session['user_id']

        cur.execute("DELETE FROM posts WHERE id = %s AND author_user_id = %s", (post_id, current_user_id))
        if cur.rowcount == 0:
            g.conn.rollback()
            cur.close()
            return '', 404
        g.conn.commit()
        cur.close()
        return '', 200
    except Exception as e:
        g.conn.rollback()
        cur.close()
        logger.error(f"Ошибка удаления поста: {e}")
        return '', 500


@app.route('/post/get/<post_id>', methods=['GET'])
def get_post(post_id):
    cur = g.conn.cursor()
    try:
        cur.execute("SELECT id, text, author_user_id FROM posts WHERE id = %s", (post_id,))
        post = cur.fetchone()
        cur.close()

        if not post:
            return '', 404

        return jsonify(dict(post)), 200
    except Exception as e:
        cur.close()
        logger.error(f"Ошибка получения поста: {e}")
        return '', 500


@app.route('/post/feed', methods=['GET'])
def post_feed():
    token = request.headers.get('Authorization')
    if not token or not token.startswith('Bearer '):
        return '', 401
    token = token.split(' ')[1]

    cur = g.conn.cursor()
    try:
        cur.execute("SELECT user_id FROM sessions WHERE token = %s", (token,))
        session = cur.fetchone()
        if not session:
            cur.close()
            return '', 401
        current_user_id = session['user_id']

        limit = int(request.args.get('limit', 10))
        offset = int(request.args.get('offset', 0))

        cur.execute('''
            SELECT p.id, p.text, p.author_user_id
            FROM posts p
            JOIN friends f ON p.author_user_id = f.friend_id
            WHERE f.user_id = %s
            ORDER BY p.id DESC
            LIMIT %s OFFSET %s
        ''', (current_user_id, limit, offset))
        posts = cur.fetchall()
        cur.close()
        return jsonify([dict(p) for p in posts]), 200
    except Exception as e:
        g.conn.rollback()
        cur.close()
        logger.error(f"Ошибка ленты: {e}")
        return '', 500


@app.route('/dialog/<to_user>/send', methods=['POST'])
def send_message(to_user):
    token = request.headers.get('Authorization')
    if not token or not token.startswith('Bearer '):
        return '', 401
    token = token.split(' ')[1]

    try:
        tnt = get_tarantool()
        data = request.get_json()
        if not data or 'text' not in data:
            return '', 400
        text = data['text']

        response = tnt.call('auth_send_message', token, to_user, text)
        if not response.data:
            return '', 401
        return '', 200
    except Exception as e:
        logger.error(f"Ошибка отправки сообщения: {e}")
        return '', 500


@app.route('/dialog/<other_user>/list', methods=['GET'])
def get_dialog(other_user):
    token = request.headers.get('Authorization')
    if not token or not token.startswith('Bearer '):
        return '', 401
    token = token.split(' ')[1]

    try:
        tnt = get_tarantool()
        response = tnt.call('auth_get_dialog', token, other_user)
        if not response.data:
            return '', 401
        messages = response.data[0]
        return jsonify(messages), 200
    except Exception as e:
        logger.error(f"Ошибка получения диалога: {e}")
        return '', 500

if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=8000, debug=False)
else:
    try:
        init_db()
    except Exception as e:
        logger.warning(f"DB init skipped (concurrent init): {e}")