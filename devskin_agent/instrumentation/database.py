"""Database instrumentation for DevSkin APM Agent"""

import time
from typing import Any, Callable
from datetime import datetime
from ..types import SpanKind, SpanStatus
from ..span import SpanBuilder


def instrument_databases(agent: Any) -> None:
    """Instrument all supported database drivers"""
    try:
        _instrument_mysql(agent)
    except Exception as e:
        if agent.config.debug:
            print(f'[DevSkin Agent] Failed to instrument MySQL: {e}')

    try:
        _instrument_postgresql(agent)
    except Exception as e:
        if agent.config.debug:
            print(f'[DevSkin Agent] Failed to instrument PostgreSQL: {e}')

    try:
        _instrument_mongodb(agent)
    except Exception as e:
        if agent.config.debug:
            print(f'[DevSkin Agent] Failed to instrument MongoDB: {e}')

    try:
        _instrument_redis(agent)
    except Exception as e:
        if agent.config.debug:
            print(f'[DevSkin Agent] Failed to instrument Redis: {e}')


def _instrument_mysql(agent: Any) -> None:
    """Instrument MySQL drivers (mysqlclient, pymysql, mysql-connector-python)"""

    # Try MySQLdb (mysqlclient)
    try:
        import MySQLdb
        _patch_db_cursor(agent, MySQLdb, 'mysql')
        if agent.config.debug:
            print('[DevSkin Agent] MySQLdb instrumentation enabled')
    except ImportError:
        pass

    # Try pymysql
    try:
        import pymysql
        _patch_db_cursor(agent, pymysql, 'mysql')
        if agent.config.debug:
            print('[DevSkin Agent] PyMySQL instrumentation enabled')
    except ImportError:
        pass

    # Try mysql-connector-python
    try:
        import mysql.connector
        _patch_db_cursor(agent, mysql.connector, 'mysql')
        if agent.config.debug:
            print('[DevSkin Agent] MySQL Connector instrumentation enabled')
    except ImportError:
        pass


def _instrument_postgresql(agent: Any) -> None:
    """Instrument PostgreSQL drivers (psycopg2, psycopg)"""

    # Try psycopg2
    try:
        import psycopg2
        _patch_db_cursor(agent, psycopg2, 'postgresql')
        if agent.config.debug:
            print('[DevSkin Agent] Psycopg2 instrumentation enabled')
    except ImportError:
        pass

    # Try psycopg3
    try:
        import psycopg
        _patch_db_cursor(agent, psycopg, 'postgresql')
        if agent.config.debug:
            print('[DevSkin Agent] Psycopg3 instrumentation enabled')
    except ImportError:
        pass


def _instrument_mongodb(agent: Any) -> None:
    """Instrument MongoDB (pymongo)"""
    try:
        import pymongo

        original_command = pymongo.collection.Collection._command

        def patched_command(self, sock_info, command, *args, **kwargs):
            if not agent.should_sample():
                return original_command(self, sock_info, command, *args, **kwargs)

            operation = list(command.keys())[0] if command else 'unknown'
            collection_name = self.name
            db_name = self.database.name

            # Get connection info
            client = self.database.client
            address = client.address
            host = address[0] if address else 'localhost'
            port = address[1] if address and len(address) > 1 else 27017

            span = SpanBuilder(
                f'mongodb.{operation}',
                SpanKind.CLIENT,
                agent.config.service_name,
                agent.config.service_version,
                agent.config.environment,
                agent
            )

            span.set_attributes({
                'db.system': 'mongodb',
                'db.name': db_name,
                'db.mongodb.collection': collection_name,
                'db.operation': operation,
                'db.statement': str(command)[:1000],
                'net.peer.name': host,
                'net.peer.port': port,
            })

            try:
                result = original_command(self, sock_info, command, *args, **kwargs)
                span.set_status(SpanStatus.OK)
                span.end()
                return result
            except Exception as e:
                span.set_status(SpanStatus.ERROR, str(e))
                span.set_attribute('error', True)
                span.set_attribute('error.message', str(e))
                span.end()
                raise

        pymongo.collection.Collection._command = patched_command

        if agent.config.debug:
            print('[DevSkin Agent] PyMongo instrumentation enabled')
    except ImportError:
        pass


def _instrument_redis(agent: Any) -> None:
    """Instrument Redis (redis-py)"""
    try:
        import redis

        original_execute_command = redis.Redis.execute_command

        def patched_execute_command(self, *args, **kwargs):
            if not agent.should_sample():
                return original_execute_command(self, *args, **kwargs)

            command_name = args[0] if args else 'unknown'
            command_args = args[1:] if len(args) > 1 else []

            # Get connection info
            connection_pool = self.connection_pool
            host = getattr(connection_pool.connection_kwargs, 'host', 'localhost')
            port = getattr(connection_pool.connection_kwargs, 'port', 6379)
            db = getattr(connection_pool.connection_kwargs, 'db', 0)

            span = SpanBuilder(
                f'redis.{command_name}',
                SpanKind.CLIENT,
                agent.config.service_name,
                agent.config.service_version,
                agent.config.environment,
                agent
            )

            statement = f"{command_name} {' '.join(str(a) for a in command_args[:3])}"[:500]

            span.set_attributes({
                'db.system': 'redis',
                'db.name': str(db),
                'db.operation': str(command_name).upper(),
                'db.statement': statement,
                'net.peer.name': host,
                'net.peer.port': port,
            })

            try:
                result = original_execute_command(self, *args, **kwargs)
                span.set_status(SpanStatus.OK)
                span.end()
                return result
            except Exception as e:
                span.set_status(SpanStatus.ERROR, str(e))
                span.set_attribute('error', True)
                span.set_attribute('error.message', str(e))
                span.end()
                raise

        redis.Redis.execute_command = patched_execute_command

        if agent.config.debug:
            print('[DevSkin Agent] Redis instrumentation enabled')
    except ImportError:
        pass


def _patch_db_cursor(agent: Any, module: Any, db_system: str) -> None:
    """Generic DB-API 2.0 cursor patching for SQL databases"""
    try:
        # Get the cursor class
        connection_class = None

        if hasattr(module, 'connect'):
            # Create a temporary connection to get the cursor class
            try:
                temp_conn = module.connect.__self__ if hasattr(module.connect, '__self__') else None
                if temp_conn and hasattr(temp_conn, 'cursor'):
                    cursor_class = type(temp_conn.cursor())
                elif hasattr(module, 'cursors') and hasattr(module.cursors, 'Cursor'):
                    cursor_class = module.cursors.Cursor
                else:
                    # Fallback: patch the connection's cursor method
                    original_connect = module.connect

                    def patched_connect(*args, **kwargs):
                        conn = original_connect(*args, **kwargs)
                        _patch_connection(agent, conn, db_system)
                        return conn

                    module.connect = patched_connect
                    return
            except:
                pass

    except Exception as e:
        if agent.config.debug:
            print(f'[DevSkin Agent] Failed to patch {db_system} cursor: {e}')


def _patch_connection(agent: Any, connection: Any, db_system: str) -> None:
    """Patch a database connection's cursor method"""
    original_cursor = connection.cursor

    def patched_cursor(*args, **kwargs):
        cursor = original_cursor(*args, **kwargs)
        _patch_cursor_execute(agent, cursor, connection, db_system)
        return cursor

    connection.cursor = patched_cursor


def _patch_cursor_execute(agent: Any, cursor: Any, connection: Any, db_system: str) -> None:
    """Patch cursor.execute method"""
    original_execute = cursor.execute

    def patched_execute(query, params=None):
        if not agent.should_sample():
            return original_execute(query, params)

        # Extract query type
        query_type = 'unknown'
        if isinstance(query, str):
            query_upper = query.strip().upper()
            if query_upper.startswith('SELECT'):
                query_type = 'SELECT'
            elif query_upper.startswith('INSERT'):
                query_type = 'INSERT'
            elif query_upper.startswith('UPDATE'):
                query_type = 'UPDATE'
            elif query_upper.startswith('DELETE'):
                query_type = 'DELETE'

        span = SpanBuilder(
            f'{db_system}.query',
            SpanKind.CLIENT,
            agent.config.service_name,
            agent.config.service_version,
            agent.config.environment,
            agent
        )

        span.set_attributes({
            'db.system': db_system,
            'db.operation': query_type,
            'db.statement': str(query)[:1000],
        })

        try:
            result = original_execute(query, params)
            span.set_status(SpanStatus.OK)
            if cursor.rowcount >= 0:
                span.set_attribute('db.rows_affected', cursor.rowcount)
            span.end()
            return result
        except Exception as e:
            span.set_status(SpanStatus.ERROR, str(e))
            span.set_attribute('error', True)
            span.set_attribute('error.message', str(e))
            span.end()
            raise

    cursor.execute = patched_execute
