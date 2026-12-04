"""Private, persistent local Service runner for MCP hot operations."""
import json
import sys

from .core import Error
from .platform_runtime import bind_child_process_lifetime, configure_utf8_stdio
from .service import Service


def result(operation, args, workspace):
    try:
        return {'ok': True, 'result': Service(workspace).call(operation, args)}
    except Error as error:
        return {'ok': False, 'error': {'code': error.code, 'message': error.message}}
    except (TypeError, ValueError) as error:
        return {'ok': False, 'error': {'code': 'INVALID_ARGUMENT', 'message': str(error)}}
    except Exception as error:
        return {'ok': False, 'error': {
            'code': 'INTERNAL_ERROR', 'message': f'{type(error).__name__}: {error}',
        }}


def main():
    configure_utf8_stdio()
    bind_child_process_lifetime()
    if len(sys.argv) != 2:
        raise SystemExit('workspace argument required')
    workspace = sys.argv[1]
    for line in sys.stdin:
        try:
            operation, args = json.loads(line)
            reply = result(operation, args, workspace)
        except (TypeError, ValueError) as error:
            reply = {'ok': False, 'error': {'code': 'INVALID_ARGUMENT', 'message': str(error)}}
        print(json.dumps(reply, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
