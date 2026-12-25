#!/usr/bin/env python3
"""Check and configure TK5 Update 6 for the tk5 image.

Update 6 comes with UFSD, HTTPD, mvsMF and FTPD installed: their load
libraries (UFSD.LINKLIB, HTTPD.LINKLIB, MVSMF.LINKLIB, FTPD.LINKLIB) on
the TK5 volumes, their procedures in SYS2.PROCLIB and their configuration
in SYS2.SYSINLIB. Its STARTSTD and SDSTD already start and stop the three
servers; its minimal scripts STARTMIN and SDMIN (the configuration the
image runs) do not. Nothing is installed here. Runs at image build time in
/tk5:

  1. IPLs TK5 (minimal configuration, as the image runs it).
  2. Checks that the four load libraries hold their modules.
  3. S UFSD / S HTTPD / S FTPD in SYS1.PARMLIB(STARTMIN), and the matching
     P commands in SYS1.PARMLIB(SDMIN*). SDSTD already has them.
  4. Domain 1's minimum MPL in SYS1.PARMLIB(IEAIPS00) from 1 to 10.
  5. Starts the three servers and checks what runs: the banners against
     the versions, the identities (HTTPD004I, FTPD004I), the readiness
     messages, /zosmf/info against MVSMF_VERSION, the console route
     (/zosmf/restconsoles/v1/log: 401 without a login, 200 for HERC01,
     403 for HERC03; mvs-docker#44), an FTP login, and FTPAUTH refusing
     the FTPD user.
  6. Shuts TK5 down with its own scripts (scripts/shutdown), the servers
     still running: BSPPILOT's shutdown scripts stop them (step 3).

Job output goes to the class A printer, prt/prt00e.txt; a failed build
shows its tail. Printers and logs are emptied at the end.
"""
import base64
import ftplib
import glob
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

TK5 = '/tk5'
LOGFILE = f'{TK5}/log/3033.log'
PRINTER = f'{TK5}/prt/prt00e.txt'
READER_PORT = int(os.environ.get('RDRPORT', '3505'))
FTP_PORT = 2121
HTTP_PORT = 8080
USER, PASSWORD = 'HERC01', 'CUL8TR'
HERCULES_TIMEOUT = 300
JOB_TIMEOUT = 300
START_TIMEOUT = 120

PRODUCTS = [   # name, version env: the levels TK5 Update 6 carries
    ('ufsd', 'UFSD_VERSION'),
    ('httpd', 'HTTPD_VERSION'),
    ('mvsmf', 'MVSMF_VERSION'),
    ('ftpd', 'FTPD_VERSION'),
]

# The product load libraries of TK5 Update 6 are on TK5002 (LISTCAT).
PRODUCT_VOLUME = 'TK5002'
# The members each product's load library holds on TK5 Update 6.
PRODUCT_MEMBERS = {
    'UFSD.LINKLIB': {'UFSD', 'UFSDCLNP', 'UFSDSSIR', 'UFSFMT'},
    'HTTPD.LINKLIB': {'HTTPD', 'HTTPDM', 'HTTPDMTT', 'HTTPDSRV'},
    'MVSMF.LINKLIB': {'MVSMF'},
    'FTPD.LINKLIB': {'FTPD'},
}

JOBCARD = """//{name:<8} JOB (TSO),'{title}',CLASS=A,MSGCLASS=A,
//             MSGLEVEL=(1,1),REGION=0M,USER={user},PASSWORD={pw}"""


START_TIME = time.time()


def log(msg):
    print(f'[setup {time.time() - START_TIME:6.1f}s] {msg}', flush=True)

def jobcard(name, title):
    return JOBCARD.format(name=name, title=title[:20], user=USER, pw=PASSWORD)

def read_log():
    try:
        with open(LOGFILE, 'r', errors='replace') as f:
            return f.read()
    except FileNotFoundError:
        return ''

def read_printer():
    try:
        with open(PRINTER, 'rb') as f:
            return f.read().decode('latin-1')
    except FileNotFoundError:
        return ''

def wait_for_string(target, timeout=HERCULES_TIMEOUT, since=0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if target in read_log()[since:]:
            return True
        time.sleep(1)
    return False

def dump_tails():
    lines = read_log().splitlines()[-30:]
    log('  hercules log tail:')
    for l in lines:
        print(f'    | {l}', flush=True)
    content = [l.rstrip() for l in read_printer().replace('\f', '\n').splitlines()
               if l.strip()][-80:]
    log(f'  printer tail ({PRINTER}):')
    for l in content:
        print(f'    > {l}', flush=True)

def fail(herc, msg):
    log(f'ERROR: {msg}')
    time.sleep(3)
    dump_tails()
    herc.kill()
    sys.exit(1)

def console(herc, *commands):
    for c in commands:
        log(f'  console: {c}')
        herc.stdin.write(f'/{c}\n'.encode())
        herc.stdin.flush()
        time.sleep(1)

def hercules_cmd(herc, cmd):
    herc.stdin.write(f'{cmd}\n'.encode())
    herc.stdin.flush()

def to_reader(herc, data):
    """Send a deck to the reader; after a devinit it takes a moment to bind."""
    deadline = time.time() + 30
    while True:
        try:
            s = socket.create_connection(('127.0.0.1', READER_PORT), timeout=30)
            break
        except OSError:
            if time.time() > deadline:
                fail(herc, f'card reader port {READER_PORT} not available')
            time.sleep(1)
    s.sendall(data)
    s.close()

def submit(herc, jcl, timeout=JOB_TIMEOUT):
    """Submit through the ASCII reader; return the job's printed output.

    Waits for $HASP395 <name> ENDED on the console, then for JES2 to have
    printed the job (the END JOB separator for it on PRINTER1).
    """
    name = re.match(r'//(\S+)', jcl).group(1)
    long = [l for l in jcl.splitlines() if len(l) > 80]
    if long:    # the reader cuts every card at column 80
        fail(herc, f'job {name}: line longer than 80 columns: {long[0]!r}')
    since = len(read_log())
    poff = len(read_printer())
    to_reader(herc, jcl.encode('ascii'))
    if not wait_for_string(f'$HASP395 {name}', timeout, since):
        fail(herc, f'job {name} did not end within {timeout}s')
    end = re.compile(r'END\s+JOB\s+\d+\s+' + re.escape(name) + r'\b')
    deadline = time.time() + 60
    while time.time() < deadline:
        out = read_printer()[poff:]
        if end.search(out):
            time.sleep(2)
            return read_printer()[poff:]
        time.sleep(1)
    fail(herc, f'job {name}: no printed output')

def step_codes(out):
    """[(step, 'nnnn' | 'NOT EXECUTED' | 'ABEND ...')] from IEF142I/IEF272I/IEF450I."""
    res = []
    for m in re.finditer(r'IEF142I \S+ (\S+)(?: \S+)? - STEP WAS EXECUTED - COND CODE (\d{4})', out):
        res.append((m.group(1), m.group(2)))
    for m in re.finditer(r'IEF272I \S+ (\S+)(?: \S+)? - STEP WAS NOT EXECUTED', out):
        res.append((m.group(1), 'NOT EXECUTED'))
    for m in re.finditer(r'IEF450I \S+ (\S+)(?: \S+)? - ABEND (\S+)', out):
        res.append((m.group(1), f'ABEND {m.group(2)}'))
    return res

def run_job(herc, jcl, allowed=None, timeout=JOB_TIMEOUT):
    """Submit; fail unless every step ran and ended with a code in allowed."""
    name = re.match(r'//(\S+)', jcl).group(1)
    out = submit(herc, jcl, timeout)
    codes = step_codes(out)
    if not codes:
        fail(herc, f'job {name}: no step ran (JCL error?)')
    for step, cc in codes:
        ok = cc in (allowed or {}).get(step, ('0000',))
        log(f'  {name}.{step}: {cc}{"" if ok else "  <-- unexpected"}')
        if not ok:
            fail(herc, f'job {name} step {step} ended {cc}')
    return out

def start_hercules():
    log('Starting Hercules (TK5, minimal configuration)...')
    os.makedirs(f'{TK5}/log', exist_ok=True)
    herc = subprocess.Popen(
        ['hercules', '-d', '-f', 'conf/tk5.cnf'],
        stdin=subprocess.PIPE, stdout=open(LOGFILE, 'w'),
        stderr=subprocess.STDOUT, cwd=TK5)
    if not wait_for_string('HHC01413I', 60):
        fail(herc, 'no Hercules banner')
    banner = re.search(r'HHC01413I .*', read_log()).group(0)
    log(f'  {banner}')
    ref = os.environ.get('HERCULES_REF', '')
    sha = re.search(r'-g([0-9a-f]{7,})', banner)
    if not sha or not ref.startswith(sha.group(1)):
        fail(herc, f'Hercules is not {ref}')
    if not wait_for_string('IKT005I', HERCULES_TIMEOUT):
        fail(herc, 'TSO not up (IKT005I)')
    log('TK5 is up (IKT005I)')
    return herc

def copy_member(herc, name, src, dst, subs=(), inserts=()):
    """Copy src to dst with string substitutions (each must hit), in REXX.

    The counter is not called o or n: those are tails of s.k.o / s.k.n,
    and REXX would substitute a variable of that name into them. No '|'
    anywhere: through the ASCII reader it does not arrive as the
    character BREXX reads as the or/concatenation operator.

    inserts: (prefix, line) -- line goes in before the first line starting
    with prefix.
    """
    # one assignment per line: the reader cuts cards at column 80
    rexx_subs = ''.join(
        f'  s.{i}.o = "{o}"\n  s.{i}.n = "{n}"\n  s.{i}.hit = 0\n'
        for i, (o, n) in enumerate(subs, 1))
    rexx_ins = ''.join(
        f'  p.{i}.o = "{o}"\n  p.{i}.n = "{n}"\n  p.{i}.hit = 0\n'
        for i, (o, n) in enumerate(inserts, 1))
    rexx = f"""/* REXX - copy a member with substitutions */
  s.0 = {len(subs)}
{rexx_subs}  p.0 = {len(inserts)}
{rexx_ins}  "ALLOC F(IN) DA('{src}') SHR REUSE"
  "EXECIO * DISKR IN (STEM L. FINIS"
  "FREE F(IN)"
  cnt = 0
  DO i = 1 TO l.0
    line = l.i
    DO k = 1 TO p.0
      IF p.k.hit = 0 & LEFT(line, LENGTH(p.k.o)) = p.k.o THEN DO
        cnt = cnt + 1; out.cnt = p.k.n; p.k.hit = 1
      END
    END
    DO k = 1 TO s.0
      x = POS(s.k.o, line)
      IF x > 0 THEN DO
        line = INSERT(s.k.n, DELSTR(line, x, LENGTH(s.k.o)), x - 1)
        s.k.hit = 1
      END
    END
    cnt = cnt + 1; out.cnt = line
  END
  DO k = 1 TO s.0
    IF s.k.hit = 0 THEN DO; SAY 'NOT FOUND:' s.k.o; EXIT 8; END
  END
  DO k = 1 TO p.0
    IF p.k.hit = 0 THEN DO; SAY 'NOT FOUND:' p.k.o; EXIT 8; END
  END
  out.0 = cnt
  "ALLOC F(OUT) DA('{dst}') SHR REUSE"
  "EXECIO" out.0 "DISKW OUT (STEM OUT. FINIS"
  "FREE F(OUT)"
  EXIT 0
"""
    run_job(herc, brexx_job(name, f'COPY {dst}'[:20], rexx))

def brexx_job(name, title, rexx):
    """A REXX program run by TK5's BREXX in a TSO batch step."""
    return f"""{jobcard(name, title)}
//REXX     EXEC PGM=IKJEFT01,PARM='BREXX EXEC',REGION=8M
//EXEC     DD  DATA,DLM=##
{rexx.strip()}
##
//SYSPRINT DD  SYSOUT=*
//SYSTSPRT DD  SYSOUT=*
//SYSTSIN  DD  DUMMY
//STDOUT   DD  SYSOUT=*,DCB=(RECFM=FB,LRECL=140,BLKSIZE=5600)
//STDERR   DD  SYSOUT=*,DCB=(RECFM=FB,LRECL=140,BLKSIZE=5600)
//STDIN    DD  DUMMY
"""


def raise_dmn1_mpl(herc):
    """DMN=1,CNSTR=(1,50,1) -> (10,50,1) in SYS1.PARMLIB(IEAIPS00).

    TK5's IEAIPS00 has MVS/CE's value, and with a minimum MPL of 1 the
    SRM keeps the swappable domain-1 started tasks swapped out for a while
    after the IPL: with the start script run early (local_conf/ipl.rc),
    FTPD's first greeting came 20 s after the connect. The same change as
    mvsce's, measured there by ftpd (ftpd#176).
    """
    log('Domain 1 minimum MPL 1 -> 10 in SYS1.PARMLIB(IEAIPS00)...')
    copy_member(herc, 'IPSDMN1', 'SYS1.PARMLIB(IEAIPS00)', 'SYS1.PARMLIB(IEAIPS00)',
                subs=[('DMN=1,CNSTR=(1,50,1) ', 'DMN=1,CNSTR=(10,50,1)')])

def start_stc(herc, name, ready, msgid, expected, extra=()):
    """S name; wait for ready; check the banner version and extra messages."""
    since = len(read_log())
    console(herc, f'S {name}')
    if not wait_for_string(ready, START_TIMEOUT, since):
        fail(herc, f'{name} not ready ({ready} not seen)')
    started = read_log()[since:]
    m = re.search(rf'{msgid} {name} (\S+)', started)
    if not m or (expected and m.group(1) != expected):
        fail(herc, f'{name}: {msgid} reports {m and m.group(1)}, expected {expected}')
    for bad in (f'{name}004W', f'{name}003W'):
        if bad in started:
            fail(herc, f'{name} start reports {bad}')
    # Each server makes one test logon at every start with a reserved user
    # ID and a password that cannot be valid: HTTPPRB (HTTPD 4.5.1,
    # mvsmf docs/installation.md), ?FTPDPRB (FTPD, ftpd docs/installation.md).
    # Its RAKF0004 refusal is the healthy outcome. An accepted test logon
    # (HTTPD042W, RAKF0002 STC ACCESS ALLOWED) means the security system
    # accepts any user ID: a failure.
    refused = re.findall(r'RAKF0004 INVALID ATTEMPT TO ACCESS SYSTEM:\s+USER:(\S+)', started)
    test_ids = {'HTTPD': 'HTTPPRB', 'FTPD': '?FTPDPRB'}
    if any(not u.startswith(('HTTPPRB', '?FTPDPRB')) for u in refused):
        fail(herc, f'{name} start: RAKF0004 for {refused}')
    if 'HTTPD042W' in started or 'RAKF0002 STC ACCESS ALLOWED' in started:
        fail(herc, f'{name} start: the security system accepts the test logon')
    if name in test_ids and not any(u.startswith(test_ids[name]) for u in refused):
        fail(herc, f'{name}: no RAKF0004 for its test logon {test_ids[name]}')
    for want in extra:
        if want not in started:
            fail(herc, f'{name}: no "{want}"')
    log(f'  {name} {m.group(1)}: {ready}' + ''.join(f', {w}' for w in extra))


def check_ftp(herc):
    try:
        with ftplib.FTP() as ftp:
            ftp.connect('127.0.0.1', FTP_PORT, timeout=60)
            welcome = ftp.getwelcome()
            ftp.login(USER, PASSWORD)
            pwd = ftp.pwd()
    except Exception as e:  # noqa: BLE001
        fail(herc, f'FTP login as {USER}: {e}')
    log(f'  FTP login as {USER}: {welcome!r}, PWD {pwd!r}')
    # TK5's FACILITY FTPAUTH is ADMIN only: HERC03 (group USER, TK5's
    # documented password) must be refused for that, not for its password.
    try:
        with ftplib.FTP() as ftp:
            ftp.connect('127.0.0.1', FTP_PORT, timeout=30)
            ftp.login('HERC03', 'PASS4U')
        fail(herc, 'FTPAUTH let HERC03 (group USER) log in')
    except ftplib.error_perm as e:
        if 'incorrect' in str(e).lower():
            fail(herc, f'FTP login as HERC03: {e} (password, not FTPAUTH)')
        log(f'  FTP login as HERC03 refused: {e}')

def shutdown(herc):
    """TK5's own shutdown, with the servers still running: the test that
    the shutdown scripts stop them."""
    log('Purging the spool...')
    console(herc, '$PJ1-9999', '$PS1-9999', '$PT1-9999')
    time.sleep(5)
    log("Shutting TK5 down (its scripts/shutdown), the servers still up...")
    since = len(read_log())
    hercules_cmd(herc, 'script scripts/shutdown')
    # 'IEE334I HALT', not 'IEE334I': the echo of scripts/shutdown's own
    # "hao tgt IEE334I" has that too.
    if not wait_for_string('IEE334I HALT', 300, since):
        fail(herc, 'shutdown: no IEE334I HALT EOD SUCCESSFUL; servers not stopped?')
    for name in ('FTPD', 'HTTPD', 'UFSD'):
        if f'$HASP395 {name}' not in read_log()[since:]:
            fail(herc, f'shutdown: {name} was not stopped')
    log('  FTPD, HTTPD and UFSD stopped by the shutdown script, IEE334I HALT EOD')
    # scripts/poweroff (armed on HHC00809I, the CPU's wait state after
    # QUIESCE) ends in quit; Hercules then exits only at EOF on stdin.
    if not wait_for_string('HHC01420I', 120, since):
        fail(herc, 'shutdown: Hercules did not begin its own shutdown (no HHC01420I)')
    log('  scripts/poweroff: Hercules shutting down (HHC01420I)')
    herc.stdin.close()
    try:
        herc.wait(timeout=120)
    except subprocess.TimeoutExpired:
        fail(herc, 'Hercules did not exit after its shutdown')

def product_members(herc, dsn, volume):
    """Member names of a PDS on VOLUME, through IEHLIST (RC checked)."""
    jcl = f"""{jobcard('LISTPDS', 'LIST ' + dsn)}
//LIST     EXEC PGM=IEHLIST
//SYSPRINT DD  SYSOUT=*
//DD1      DD  UNIT=3390,VOL=SER={volume},DISP=SHR
//SYSIN    DD  *
  LISTPDS DSNAME={dsn},VOL=3390={volume}
/*
"""
    out = run_job(herc, jcl)
    members = set()
    for line in out.splitlines():
        m = re.match(r'\s+([A-Z@#$][A-Z0-9@#$]{0,7})\s+[0-9A-F]{6,}', line)
        if m:
            members.add(m.group(1))
    return members


def check_products(herc):
    """The four load libraries of TK5 Update 6 hold their modules."""
    log('TK5 Update 6 product libraries...')
    for dsn, want in PRODUCT_MEMBERS.items():
        have = product_members(herc, dsn, PRODUCT_VOLUME)
        missing = want - have
        if missing:
            fail(herc, f'{dsn}: missing {sorted(missing)}')
        log(f'  {dsn}: {" ".join(sorted(want))}')


def add_autostart(herc):
    """S UFSD / S HTTPD / S FTPD in TK5's minimal start script.

    TK5 starts its system tasks from BSPPILOT scripts: JES2's start member
    runs SYS1.PARMLIB(STARTMIN) in the minimal configuration (the image's
    default) and (STARTSTD) in the default one. Update 6's STARTSTD starts
    the three already; STARTMIN does not. They go in ahead of the closing
    broadcast, UFSD first: HTTPD and FTPD mount from it.
    """
    log('S UFSD / S HTTPD / S FTPD into SYS1.PARMLIB(STARTMIN)...')
    lines = [('COM SE', f'CMD S {s}') for s in ('UFSD', 'HTTPD', 'FTPD')]
    copy_member(herc, 'AUTOMIN', 'SYS1.PARMLIB(STARTMIN)',
                'SYS1.PARMLIB(STARTMIN)', inserts=lines)


def stop_servers_at_shutdown(herc):
    """P FTPD / P HTTPD / P UFSD in TK5's minimal shutdown scripts.

    F BSPPILOT,SHUTNOW (and SHUTFAST, SHUTDOWN) run SYS1.PARMLIB(SDMINNOW,
    SDMINFST, SDMIN) or the SDSTD* ones, through aliases INISDxxx renews at
    every IPL. The minimal ones stop TSO, VTAM and JES2's devices but know
    nothing of our servers, and with those still up JES2 never says
    $HASP099 ALL AVAILABLE FUNCTIONS COMPLETE: the shutdown stopped after
    BSPPILOT ENDED. FTPD and HTTPD go first, UFSD after them; IF skips a
    server that is not running. Update 6's SDSTD* already stop them.
    """
    log('P FTPD / P HTTPD / P UFSD into the minimal BSPPILOT shutdown scripts...')
    lines = [('COM P TSO', l) for l in (
        'IF FTPD', 'COM P FTPD', 'ENDIF', 'IF HTTPD', 'COM P HTTPD', 'ENDIF',
        'WAIT 3', 'IF UFSD', 'COM P UFSD', 'ENDIF', 'WAIT 3')]
    for m in ('SDMINNOW', 'SDMINFST', 'SDMIN'):
        copy_member(herc, f'SD{m[2:]}'[:8], f'SYS1.PARMLIB({m})',
                    f'SYS1.PARMLIB({m})', inserts=lines)
    # BSPPILOT reads SHUTNOW etc. through aliases, and a rewritten member
    # moves: the aliases still name the old text until INISDMIN renews
    # them, which TK5 does at every IPL. The build shuts down without one.
    since = len(read_log())
    console(herc, 'S INISDMIN')
    if not wait_for_string('$HASP395 INISDMIN', START_TIMEOUT, since):
        fail(herc, 'S INISDMIN did not end')
    log('  shutdown aliases renewed (INISDMIN)')


def check_mvsmf(herc, expected):
    """mvsMF's release level from /zosmf/info (AUTH=NONE in HTTPPRM0).

    /zosmf/test is served by development builds only; a release answers
    404 there (mvs-docker#44).
    """
    auth = base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode()
    req = urllib.request.Request(
        f'http://127.0.0.1:{HTTP_PORT}/zosmf/info',
        headers={'Authorization': f'Basic {auth}'})
    try:
        body = urllib.request.urlopen(req, timeout=30).read().decode()
    except Exception as e:  # noqa: BLE001 - any failure fails the build
        fail(herc, f'mvsMF /zosmf/info: {e}')
    m = re.search(r'"zosmf_full_version"\s*:\s*"([^"]+)"', body)
    if not m or (expected and m.group(1) != expected):
        fail(herc, f'mvsMF reports {body!r}, expected {expected}')
    log(f'  mvsMF {m.group(1)}: /zosmf/info')


def check_console_route(herc):
    """mvsMF's console route (mvs-docker#44), as TK5 Update 6 ships it.

    Without a login 401; HERC01 (group ADMIN) 200; HERC03 (group USER) 403:
    it authenticates, but FACILITY MVSMF.CONSOLE is READ for ADMIN only.
    """
    url = f'http://127.0.0.1:{HTTP_PORT}/zosmf/restconsoles/v1/log'

    def status(user=None, password=None):
        req = urllib.request.Request(url)
        if user is not None:
            cred = base64.b64encode(f'{user}:{password}'.encode()).decode()
            req.add_header('Authorization', f'Basic {cred}')
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code
        except OSError as e:  # URLError is an OSError: the route did not answer
            fail(herc, f'console route {url}: {e}')

    anonymous = status()
    if anonymous != 401:
        fail(herc, f'console route without a login answers {anonymous}, expected 401')
    admin = status(USER, PASSWORD)
    if admin != 200:
        fail(herc, f'console route as {USER} answers {admin}, expected 200')
    group_user = status('HERC03', 'PASS4U')
    if group_user != 403:
        fail(herc, f'console route as HERC03 answers {group_user}, expected 403')
    log('  console route: 401 without a login, 200 for HERC01, 403 for HERC03')


def main():
    versions = {p: os.environ.get(v, '') for p, v in PRODUCTS}
    for p, v in versions.items():
        if not v:
            log(f'ERROR: no version for {p} (its *_VERSION variable)')
            sys.exit(1)

    herc = start_hercules()
    check_products(herc)
    add_autostart(herc)
    stop_servers_at_shutdown(herc)
    raise_dmn1_mpl(herc)

    log('Starting the servers...')
    start_stc(herc, 'UFSD', 'UFSD001I', 'UFSD000I', versions['ufsd'])
    start_stc(herc, 'HTTPD', 'HTTPD001I', 'HTTPD000I', versions['httpd'],
              ['HTTPD004I STC IDENTITY SET TO HTTPD/USER'])
    check_mvsmf(herc, versions['mvsmf'])
    check_console_route(herc)
    start_stc(herc, 'FTPD', 'FTPD001I', 'FTPD000I', versions['ftpd'],
              ['FTPD004I STC RUNS AS FTPD/STARTED'])
    check_ftp(herc)

    shutdown(herc)
    for f in glob.glob(f'{TK5}/prt/*.txt') + glob.glob(f'{TK5}/log/*.log'):
        open(f, 'w').close()
    log('Done: TK5 Update 6 checked, servers set to autostart in the minimal configuration.')


if __name__ == '__main__':
    main()
