"""Load supported local settings without evaluating shell expressions."""
import os
from pathlib import Path


def load_dotenv(path=None, environ=None):
    path = Path(path) if path is not None else Path(__file__).with_name('.env')
    environ = os.environ if environ is None else environ
    if not path.is_file():
        return
    values = {}
    for number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[7:].lstrip()
        name, separator, value = line.partition('=')
        name, value = name.strip(), value.strip()
        if name not in ('OPENAI_API_KEY', 'OPENAI_MODEL', 'GITHUB_TOKEN'):
            continue
        if not separator or (value.startswith(('"', "'")) and
                             (len(value) < 2 or value[-1] != value[0])):
            raise ValueError(f'.env {number}행 형식을 확인하세요 (값은 표시하지 않습니다)')
        if value.startswith(('"', "'")):
            value = value[1:-1]
        else:
            value = value.split(' #', 1)[0].rstrip()
        values[name] = value
    for name, value in values.items():
        environ.setdefault(name, value)
