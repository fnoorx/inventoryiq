import os
from functools import lru_cache
import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
ENV_PATH = os.path.join(ROOT_DIR, ".env")
load_dotenv(ENV_PATH)

@lru_cache(maxsize=1)
def get_client():
    credentials_info = {
        "type": os.getenv("GOOGLE_CREDS_TYPE"),
        "project_id": os.getenv("GOOGLE_CREDS_PROJECT_ID"),
        "private_key_id": os.getenv("GOOGLE_CREDS_PRIVATE_KEY_ID"),
        "private_key": os.getenv("GOOGLE_CREDS_PRIVATE_KEY", "").replace("\\n", "\n"),
        "client_email": os.getenv("GOOGLE_CREDS_CLIENT_EMAIL"),
        "client_id": os.getenv("GOOGLE_CREDS_CLIENT_ID"),
        "auth_uri": os.getenv("GOOGLE_CREDS_AUTH_URI"),
        "token_uri": os.getenv("GOOGLE_CREDS_TOKEN_URI"),
        "auth_provider_x509_cert_url": os.getenv("GOOGLE_CREDS_AUTH_PROVIDER_X509_CERT_URL"),
        "client_x509_cert_url": os.getenv("GOOGLE_CREDS_CLIENT_X509_CERT_URL")
    }

    SCOPES = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]

    creds = Credentials.from_service_account_info(credentials_info, scopes=SCOPES)
    return gspread.authorize(creds)


def get_sheet(sheet_id, sheet_name):
    spreadsheet = get_client().open_by_key(sheet_id)
    return spreadsheet.worksheet(sheet_name)
