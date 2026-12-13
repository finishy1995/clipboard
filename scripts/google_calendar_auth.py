"""Run locally with google-auth-oauthlib and a Desktop OAuth client."""
from __future__ import annotations

import os
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow


def main() -> None:
    directory = Path('.secrets')
    flow = InstalledAppFlow.from_client_secrets_file(
        str(directory / 'google-client.json'), ['https://www.googleapis.com/auth/calendar.readonly'],
        autogenerate_code_verifier=True)
    credentials = flow.run_local_server(host='127.0.0.1', port=0, prompt='consent', access_type='offline',
                                        timeout_seconds=300, authorization_prompt_message='请在浏览器完成 Google 授权')
    if not credentials.refresh_token:
        raise SystemExit('未取得离线授权，请重新授权')
    path = directory / 'google-calendar.json'
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as file:
        file.write(credentials.to_json(strip=['token', 'id_token']))
    print(f'已保存到 {path}')


if __name__ == '__main__':
    try:
        main()
    except FileExistsError:
        raise SystemExit('凭据文件已存在，请先安全备份并移走旧文件') from None
    except Exception:
        raise SystemExit('授权失败，请检查桌面客户端配置并在浏览器完成授权') from None
