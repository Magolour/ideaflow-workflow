"""从可携带的规格 Markdown 恢复原始 JSON，不根据自然语言猜测审批。"""
import base64
import hashlib
import json
import re

MARKER = '<!-- ideaflow-spec:v1\n'


def spec_from_markdown(text: str) -> dict:
    if not isinstance(text, str):
        raise ValueError('规格 Markdown 必须是文本')
    text = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    if text.count(MARKER) != 1:
        raise ValueError('该 Markdown 缺少唯一的机读规格数据，请从需求模块重新导出 Markdown 或导入同版 spec.json')
    document, encoded = text.split(MARKER)
    match = re.fullmatch(r'([A-Za-z0-9+/=\n]+)\n-->\s*', encoded)
    if not match:
        raise ValueError('Markdown 机读规格数据损坏，请重新导出')
    try:
        envelope = json.loads(base64.b64decode(match[1].replace('\n', ''), validate=True).decode('utf-8'))
    except (ValueError, UnicodeError) as error:
        raise ValueError('Markdown 机读规格数据无法解析') from error
    if not isinstance(envelope, dict) or envelope.get('format') != 'ideaflow-spec-markdown/v1':
        raise ValueError('不支持的 Markdown 规格格式')
    digest = hashlib.sha256(document.rstrip().encode('utf-8')).hexdigest()
    if digest != envelope.get('document_sha256'):
        raise ValueError('Markdown 正文已修改，与导出时不一致，请重新生成并审查规格')
    spec = envelope.get('spec')
    if not isinstance(spec, dict) or not spec.get('spec_id') or not isinstance(spec.get('modules'), list):
        raise ValueError('Markdown 未包含完整设计规格')
    return spec
