"""Headless entry point exclusively for the IT operations evaluation pack."""
import argparse
import json
import os
import sys

from evaluation_cli import MCPClient, evaluate
from settings import load_dotenv


def main():
    parser = argparse.ArgumentParser(description='IT 운영 평가팩 전용 단발 실행')
    parser.add_argument('question', nargs='?', help='문항 전체. 생략하면 stdin을 EOF까지 읽습니다.')
    args = parser.parse_args()
    try:
        load_dotenv()
        question = args.question if args.question is not None else sys.stdin.read()
        if not question.strip():
            raise ValueError('문항이 비어 있습니다')
        client = MCPClient(os.environ.get('SLOTAGENT_MCP_URL', ''),
                           os.environ.get('SLOTAGENT_MCP_TOKEN', ''))
        answer = evaluate(question, client)
        print(json.dumps({'submitted': True, 'answer': answer}, ensure_ascii=False))
        return 0
    except Exception:
        # Do not print remote bodies, question contents, credentials or signed URLs.
        print('IT 운영 평가 실행 실패: 입력·환경 변수·MCP 연결 및 제출 상태를 확인하세요. 자동 재제출하지 않습니다.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    raise SystemExit(main())
