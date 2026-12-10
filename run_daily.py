"""Daily JSG run for GitHub Actions: read Sheet -> run engine -> write Sheet -> email.

Google auth: keyless Workload Identity Federation (workflow's google-github-actions/auth step), or
  GOOGLE_SERVICE_ACCOUNT_JSON  JSON key of a service account with Editor access to the Sheet
Env (GitHub secrets):
  SMTP_USER                    Gmail address that sends the report (samir@jerseysportsgroup.com)
  SMTP_PASS                    Google app password for SMTP_USER
  REPORT_TO                    recipient(s), comma-separated (defaults to SMTP_USER)
  REPORT_CC                    extra recipients for the daily/weekly reports only
Optional: SHEET_ID (defaults to the JSG database), DRY_RUN=1 (no Sheet writes, no email).
"""
import datetime as dt, json, os, re, smtplib, subprocess, sys, traceback
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
SHEET_ID = os.environ.get('SHEET_ID', '1hZP-C68txx08Ny4RQfi8xqMgrER74j7Hv-9kOOqTVtQ')
DISC = "'JSG | REGIONAL PROSPECT DISCOVERY'"
READS = {'log.json': "'ENGINE LOG'!B1:B4", 'disc_a.json': f'{DISC}!A2:A', 'disc_tw.json': f'{DISC}!T2:W',
         'rep.json': "'REPRESENTATION RESEARCH'!A5:F"}
DRY = os.environ.get('DRY_RUN') == '1'
WORK = os.path.join(HERE, 'run')


def sheets():
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    import google.auth
    scopes = ['https://www.googleapis.com/auth/spreadsheets']
    if os.environ.get('GOOGLE_SERVICE_ACCOUNT_JSON'):
        creds = service_account.Credentials.from_service_account_info(json.loads(os.environ['GOOGLE_SERVICE_ACCOUNT_JSON']), scopes=scopes)
    else:  # keyless: Workload Identity Federation via google-github-actions/auth
        creds, _ = google.auth.default(scopes=scopes)
    return build('sheets', 'v4', credentials=creds, cache_discovery=False).spreadsheets().values()


def iso(v):
    """ENGINE LOG dates may come back formatted (11/3/2026); the engine needs YYYY-MM-DD."""
    s = str(v).strip()
    for f in ('%Y-%m-%d', '%m/%d/%Y', '%m/%d/%y', '%Y/%m/%d'):
        try: return dt.datetime.strptime(s, f).date().isoformat()
        except ValueError: pass
    return s


def send(subject, html, extra=False):
    raw_u, raw_p = os.environ.get('SMTP_USER') or '', os.environ.get('SMTP_PASS') or ''
    clean = lambda v: re.sub(r'[^\x21-\x7e]', '', v)  # drop spaces, non-breaking spaces and any non-ASCII
    user, pw = clean(raw_u), clean(raw_p)
    print(f'[smtp] user len {len(raw_u)}->{len(user)} has@={"@" in user}; pass len {len(raw_p)}->{len(pw)}')
    to = [x.strip() for x in (os.environ.get('REPORT_TO') or user).split(',') if x.strip()]
    if extra:  # daily/weekly reports also go to REPORT_CC; status/failure notes go to REPORT_TO only
        to += [x.strip() for x in os.environ.get('REPORT_CC', '').split(',') if x.strip()]
    if DRY or not (user and pw):
        print(f'[email skipped] {subject}'); return
    m = MIMEMultipart('alternative'); m['Subject'], m['From'], m['To'] = subject, user, ', '.join(to)
    m.attach(MIMEText(html, 'html', 'utf-8'))
    with smtplib.SMTP_SSL('smtp.gmail.com', 465) as s:
        s.login(user, pw); s.sendmail(user, to, m.as_string())
    print(f'[email sent] {subject} -> {to}')


def main():
    os.makedirs(WORK, exist_ok=True)
    api = None if os.environ.get('LOCAL_INPUTS') else sheets()
    # 1. read the 4 input ranges
    for fn, rng in READS.items():
        if api is None:
            continue  # LOCAL_INPUTS=1: files already in run/
        vals = api.get(spreadsheetId=SHEET_ID, range=rng).execute().get('values', [])
        if fn == 'log.json':
            vals = [[iso(r[0])] if r else [] for r in vals]
        json.dump({'range': rng, 'values': vals}, open(os.path.join(WORK, fn), 'w'))
    # guard: scheduled runs that GitHub delays past midnight must not run before 6 AM ET,
    # or late west-coast games from the previous night would be cut off
    if os.environ.get('GITHUB_EVENT_NAME') == 'schedule' and dt.datetime.now(ZoneInfo('America/New_York')).hour < 6:
        print('too early (before 6 AM ET) - skipping this schedule slot'); return
    # guard: never apply the same day twice (a manual re-run would duplicate FEED / RANK HISTORY rows)
    today = dt.datetime.now(ZoneInfo('America/New_York')).date().isoformat()
    last = (json.load(open(os.path.join(WORK, 'log.json'))).get('values') or [['']])[0]
    if last and iso(last[0]) >= today and os.environ.get('FORCE') != '1':
        if os.environ.get('GITHUB_EVENT_NAME') == 'schedule':
            print('already ran today; backup schedule slot - nothing to do'); return
        send('JSG daily update - already ran today',
             f'<p>The Sheet was already updated for {today}, so nothing was changed. Email delivery is working.</p>')
        return
    # 2. engine
    subprocess.run([sys.executable, os.path.join(HERE, 'make_inputs.py'), WORK], check=True)
    subprocess.run([sys.executable, os.path.join(HERE, 'engine.py'), os.path.join(WORK, 'inputs.json')], check=True)
    out = os.path.join(WORK, 'out')
    ops_dir = os.path.join(out, 'ops')
    ops = [json.load(open(os.path.join(ops_dir, f))) for f in sorted(os.listdir(ops_dir)) if f.endswith('.json')]
    # 3. apply Sheet writes in order
    for i, op in enumerate(ops, 1):
        t, rng = op['tool'], op['range']
        n = len(op.get('values') or op.get('formulas') or [])
        print(f'op {i:02d} {t} {rng} rows={n}')
        if DRY or api is None:
            continue
        if t == 'append_values':
            api.append(spreadsheetId=SHEET_ID, range=rng, valueInputOption='USER_ENTERED',
                       insertDataOption='INSERT_ROWS', body={'values': op['values']}).execute()
        elif t == 'update_values':
            api.update(spreadsheetId=SHEET_ID, range=rng, valueInputOption='USER_ENTERED', body={'values': op['values']}).execute()
        elif t == 'update_formulas':
            api.update(spreadsheetId=SHEET_ID, range=rng, valueInputOption='USER_ENTERED', body={'values': op['formulas']}).execute()
        else:
            raise RuntimeError(f'unknown op {t}')
    # 4. spot-check
    if api is not None and not DRY:
        b1 = api.get(spreadsheetId=SHEET_ID, range="'ENGINE LOG'!B1").execute().get('values', [['']])[0][0]
        run_date = json.load(open(os.path.join(WORK, 'inputs.json')))['run_date']
        if iso(b1) != run_date:
            raise RuntimeError(f'spot-check failed: ENGINE LOG B1 is {b1!r}, expected {run_date}')
    # 5. email(s)
    send(open(os.path.join(out, 'email_subject.txt')).read().strip(), open(os.path.join(out, 'email.html')).read(), extra=True)
    if os.path.exists(os.path.join(out, 'weekly.html')):
        send(open(os.path.join(out, 'weekly_subject.txt')).read().strip(), open(os.path.join(out, 'weekly.html')).read(), extra=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        tb = traceback.format_exc(); print(tb)
        try:
            send('JSG daily update did not run',
                 f'<p>The daily JSG update failed on GitHub Actions.</p><pre>{re.sub("<", "&lt;", tb[-3000:])}</pre>')
        except Exception:
            traceback.print_exc()
        sys.exit(1)
