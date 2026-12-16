"""Create a durable Dropbox App Folder connection with local PKCE authorization."""
import argparse
import base64
import getpass
import hashlib
import os
import re
import secrets
import sys
import webbrowser
from urllib.parse import urlencode

from cryptography.fernet import Fernet
from padel_backup import post_json


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--output", required=True,
                        help="New private credentials file; never put it in Git or Dropbox")
    args=parser.parse_args()
    if os.path.lexists(args.output):
        sys.exit("Choose a new output file.")
    app_key=input("Dropbox App key (not App secret): ").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+",app_key):
        sys.exit("Invalid App key.")
    db_url=input("Turso database URL: ").strip()
    db_token=getpass.getpass("Turso database-scoped READ-ONLY token: ").strip()
    for value in (db_url, db_token):
        if not re.fullmatch(r"[A-Za-z0-9_:.\-/]+", value):
            sys.exit("Invalid database URL or token.")
    verifier=secrets.token_urlsafe(48)
    challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    q=urlencode({"client_id":app_key,"response_type":"code","code_challenge":challenge,
                 "code_challenge_method":"S256","token_access_type":"offline",
                 "scope":"files.content.write"})
    url="https://www.dropbox.com/oauth2/authorize?"+q
    print("Approve only the single app folder. Then enter the authorization code locally.")
    print(url)
    webbrowser.open(url)
    code=getpass.getpass("Dropbox authorization code: ").strip()
    obj=post_json("https://api.dropboxapi.com/oauth2/token",urlencode(
        {"grant_type":"authorization_code","client_id":app_key,"code":code,
         "code_verifier":verifier}).encode(),
        {"Content-Type":"application/x-www-form-urlencoded"})
    refresh=obj["refresh_token"]
    if not re.fullmatch(r"[A-Za-z0-9_:.\-/]+", refresh):
        sys.exit("Unexpected Dropbox refresh token format.")
    values={"DROPBOX_APP_KEY":app_key,"DROPBOX_REFRESH_TOKEN":refresh,
            "TURSO_DATABASE_URL":db_url,"TURSO_BACKUP_READ_TOKEN":db_token,
            "PADEL_BACKUP_KEY":Fernet.generate_key().decode()}
    fd=os.open(args.output,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w") as file:
        for k,v in values.items():
            file.write(f"export {k}={v}\n")
    print("Private configuration created. Save the recovery key separately from Dropbox.")


if __name__=="__main__":
    main()
