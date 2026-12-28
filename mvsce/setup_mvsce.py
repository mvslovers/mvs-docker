#!/usr/bin/env python3
"""Check UFSD, HTTPD, mvsMF and FTPD on MVS/CE 4.1.2, and the RAKF it carries.

MVS/CE 4.1.2 installs UFSD, HTTPD, mvsMF and FTPD through SMP (not
started), including the STC procedures, the parmlib members and the UFS
disks. This script installs nothing into them. It reads the libraries,
the procedures and the RAKF of the base image, starts the servers and
checks what runs against the levels the build is pinned to. Any difference
fails the build.

  UFSD.LINKLIB, HTTPD.LINKLIB  load libraries
  MVSMF.LINKLIB                mvsMF's load library (in the HTTPD proc's STEPLIB)
  FTPD.LINKLIB                 load library of the FTPD proc
  UFSD.ROOT, HTTPD.WEBROOT.UFS,
  UFSD.SCRATCH, *.UFSHOME      the UFS disks

The build runs in one Hercules session, the IPL of the base image.

  1. Checks the RAKF of the base image by content, not by return code:
     ICHSFR00 in SYS1.LPALIB holds 'UNDEFINED CLASS' / 'RAKF0012', and
     ICHSEC00 in SYS1.LINKLIB (the class descriptor table) the entry
     JESSPOOL with length byte 8. Then checks the storage of the running
     MVS against the same content, found through the CVT.
  2. Writes SYS2.PARMLIB(HTTPPRM0) in the form mvsMF documents.
  3. Adds S UFSD / S HTTPD / S FTPD to SYS1.PARMLIB(COMMND00), and raises
     domain 1's minimum MPL in SYS1.PARMLIB(IEAIPS00) from 1 to 10.
  4. Checks the RAKF of the base image for the two servers that switch
     identity at startup: the users FTPD and HTTPD in group STARTED, the
     facilities FTPAUTH (ADMIN and USER, READ), MVSMF.CONSOLE and SVC244
     (SVC244 for STARTED and UFSROOT), as ftpd's docs/FTPD_RAKF_SETUP.md
     and httpd's docs/installation.md describe. The build defines none of
     them: the base carries them, and the job reads them.
     RAKF takes the group of a started task from its USERS entry, and
     FACILITY SVC244 needs READ for that group, so both users stay in
     STARTED (operations authority N): in group USER HTTPD stops with
     HTTPD012E, and STCGROUP would hold ALTER on DATASET *.
     The base image already gives IBMUSER and MVSCE01 the SPECIAL flag in
     USERS, which RAKF requires for ALTUSER, PERMIT and the like; the build
     checks it and sets only the two passwords, with ALTUSER.
  5. Starts all three and checks what is actually running: the UFSD000I,
     HTTPD000I and FTPD000I banners against UFSD_VERSION / HTTPD_VERSION /
     FTPD_VERSION, no RAKF0004 for either server but the probe user of
     each (HTTPPRB, ?FTPDPRB), no HTTPD004W / FTPD004W,
     no HTTPD012E and no APF SETUP FAILED, FTPD004I,
     FTPD001I READY, an FTP login, the FTPD user refused by FTPAUTH
     (530 Not authorized for FTP access), and
     /zosmf/info zosmf_full_version against MVSMF_VERSION (a release has no
     /zosmf/test), and the console route
     /zosmf/restconsoles/v1/log (401 without a login, 200 for IBMUSER).
     A build that installed nothing therefore fails instead of publishing
     the previous level.
  6. Adds P FTPD / P HTTPD / P UFSD to MVS/CE's SCRIPTS/SHUTDOWN.RC, purges
     the spool and shuts MVS down with MVS/CE's own SHUTFAST, the servers
     still running, so the build fails if the shutdown does not stop them.

The jobs print their output (MSGCLASS=A) to printers/prt00e.txt, whose
tail a failed build shows; the file is emptied at the end.

After MVS is down the JES2 state goes back to what it was before the first
IPL. Then the finished image is checked: the two generated passwords must not
be in any file of it (EBCDIC and ASCII), SYS2.PARMLIB(HTTPPRM0) must hold the
card images written here, and the two servers' RAKF records must carry their
password hashes. The build fails if one of these does not hold.

Run from /MVSCE with the DASDs at DASD/*.
"""
import base64
import ftplib
import hashlib
import json
import mmap
import os
import re
import secrets
import shutil
import socket
import string
import subprocess
import sys
import time
import urllib.error
import urllib.request

EBCDIC_PORT = 3506
ASCII_PORT = 3505
HTTP_PORT = 8080
FTP_PORT = 2121
HERCULES_TIMEOUT = 300  # seconds to wait for MVS IPL
JOB_TIMEOUT = 180       # seconds to wait for a single job
START_TIMEOUT = 120     # seconds to wait for an STC banner
SHUTDOWN_TIMEOUT = 300  # seconds for SHUTFAST to quit Hercules
RAKF_LEVEL = 'V2R1M0'  # RAKF 2.1.0, as ICHSEC00 names it

USER = 'IBMUSER'
PASSWORD = 'SYS1'

LOGFILE = '/tmp/hercules-build.log'    # set per Hercules session
PRINTER = '/MVSCE/printers/prt00e.txt'    # JES2 PRINTER1, class A

DASD_DIR = '/MVSCE/DASD'
# The JES2 volumes, copied before the first IPL and put back after the build
# (restore_jes2_volumes). Both copies come from the same moment, so the
# checkpoint still matches the JES2 data it describes.
JES2_VOLUMES = ['spool1.3350', 'mvs000.3350']
JES2_BACKUP = '/tmp/jes2-before-build'
RESTORE_DIR = '/tmp/restore-jes2'
SCAN_DIR = '/tmp/scan-dasd'
# The JES2 checkpoint data set. On the checkpoint volume only its tracks go
# back: the rest of that volume (PARMLIB, RAKF) keeps what the build wrote.
CKPT_DSN = 'SYS1.HASPCKPT'
CKD_HEADER = 512      # bytes before the first track of a plain CKD file
# A string that must be found on each decompressed JES2 volume: if the scan
# cannot read it, the scan is blind and the build fails.
JES2_CANARY = {'spool1.3350': 'SYS1.HASPACE', 'mvs000.3350': 'SYS1.HASPCKPT'}
# The RAKF record of a started task: name, the flag 1, the group STARTED. The
# password hash sits in the columns after the flags (0-based 30 to 65); a
# record without a hash has zeros there.
RAKF_HASH_COLS = (30, 66)

# The z/OSMF routes as mvsMF documents them (docs/installation.md, "Register
# the routes"). First match wins, so the specific routes precede /zosmf/*.
# The two endpoints that resolve the caller themselves are public, everything
# else needs a login and answers a bare 401 (no browser dialog) without one.
# RES_NOPROFILE=DENY refuses a RES= route whose RAKF profile is missing; the
# profile for the console route comes with the base; setup_rakf checks it
# before HTTPD starts.
HTTPPRM0 = """\
# HTTPPRM0 - written by mvsce (mvslovers/mvs-docker)
PORT=8080
DOCROOT=/www
RES_NOPROFILE=DENY
MOD=MVSMF /zosmf/info                    AUTH=NONE
MOD=MVSMF /zosmf/services/authenticate   AUTH=NONE
MOD=MVSMF /zosmf/restconsoles/*          AUTH=TOKEN RES=FACILITY:MVSMF.CONSOLE
MOD=MVSMF /zosmf/*                       AUTH=TOKEN
"""

JOBCARD = """//{name:<8} JOB (TSO),'{title}',CLASS=A,MSGCLASS=A,
//             MSGLEVEL=(1,1),REGION={region},USER={user},PASSWORD={pw}{group}"""

# BREXX, the way MVS/CE's own MVP procedure runs it
BREXX_DDS = """//TSOLIB   DD DSN=BREXX.CURRENT.RXLIB,DISP=SHR
//RXLIB    DD DSN=BREXX.CURRENT.RXLIB,DISP=SHR
//SYSPRINT DD SYSOUT=*
//SYSTSPRT DD SYSOUT=*
//SYSTSIN  DD DUMMY
//STDOUT   DD SYSOUT=*,DCB=(RECFM=FB,LRECL=140,BLKSIZE=5600)
//STDERR   DD SYSOUT=*,DCB=(RECFM=FB,LRECL=140,BLKSIZE=5600)
//STDIN    DD DUMMY"""


def log(msg):
    elapsed = time.time() - START_TIME
    print(f'[setup {elapsed:6.1f}s] {msg}', flush=True)


def jobcard(name, title, group=None, region='6144K'):
    """group: run connected to that RAKF group instead of the default one.

    region: on the JOB card it replaces every REGION= of the steps. Never
    0M: that makes the region the whole private area (9520K), and a program
    that takes what it can get with a variable GETMAIN, as AMBLIST does,
    leaves no page for subpools 229 and 230. CLOSE then ends S80A, recovery
    gets no storage either, and the address space is ended with S40D
    (mvs-docker#48).
    """
    return JOBCARD.format(name=name, title=title[:20], user=USER, pw=PASSWORD,
                          region=region,
                          group=f',\n//             GROUP={group}' if group else '')


def wait_for_port(port, timeout=60):
    """Wait until a TCP port is accepting connections."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=2):
                return True
        except OSError:
            time.sleep(1)
    return False


def read_log():
    try:
        with open(LOGFILE, 'r', errors='replace') as f:
            return f.read()
    except FileNotFoundError:
        return ''


def wait_for_string(target, timeout=HERCULES_TIMEOUT, since=0):
    """Wait for a string to appear in the Hercules log after offset since."""
    start = time.time()
    while time.time() - start < timeout:
        if target in read_log()[since:]:
            return True
        time.sleep(2)
    return False


def wait_for_line(prefix, timeout=HERCULES_TIMEOUT, since=0):
    """Wait for a log line that starts (after its timestamp) with prefix.

    Unlike wait_for_string, not fooled by Hercules echoing a hao rule that
    names the same text ("HHC01603I hao tgt HHC00809I ...").
    """
    pat = re.compile(r'^\d\d:\d\d:\d\d ' + re.escape(prefix), re.M)
    start = time.time()
    while time.time() - start < timeout:
        if pat.search(read_log()[since:]):
            return True
        time.sleep(2)
    return False


def dump_log_tail(lines=20):
    content = read_log().splitlines()
    log(f'  log tail ({len(content)} lines total):')
    for l in content[-lines:]:
        print(f'    | {l}', flush=True)


def dump_printer_tail(lines=60):
    """The job output: what a condition code alone does not say."""
    time.sleep(5)   # JES2 prints a job after it has ended
    try:
        with open(PRINTER, 'r', errors='replace') as f:
            content = [l.rstrip() for l in f.read().splitlines() if l.strip()]
    except FileNotFoundError:
        return
    log(f'  printer tail ({PRINTER}):')
    for l in content[-lines:]:
        print(f'    > {l}', flush=True)


def fail(herc, msg):
    log(f'ERROR: {msg}')
    dump_log_tail()
    dump_printer_tail()
    herc.kill()
    sys.exit(1)


def submit_ascii(jcl):
    """Submit JCL via the ASCII card reader."""
    with socket.create_connection(('127.0.0.1', ASCII_PORT)) as sock:
        sock.sendall(jcl.encode())


def run_job(herc, name, submit, steps, timeout=JOB_TIMEOUT):
    """Submit a job, wait for its $HASP395 and check every step's CC.

    $HASP395 only says the job ended. Each step that ran writes an IEFACTRT
    line ending in '/<cc>/<jobname>'; a step bypassed by COND writes none.
    So each of the given steps must appear, and each with CC 00000, or with
    one of the CCs of a ('step', '00004') entry. A step of a cataloged
    procedure is named after the procedure's step, not the EXEC statement:
    an SMP job has to be one step.
    """
    since = len(read_log())
    submit()
    if not wait_for_string(f'$HASP395 {name}', timeout, since):
        fail(herc, f'job {name} did not complete')
    time.sleep(2)
    pat = re.compile(r'IEFACTRT (\S+)\s*/[^/]*/[^/]*/[^/]*/([^/]+)/'
                     + re.escape(name) + r'\s*$')
    ccs = {}
    for line in read_log()[since:].splitlines():
        m = pat.search(line)
        if m:
            ccs[m.group(1)] = m.group(2).strip()
    shown = []
    for step in steps:
        step, ok = step if isinstance(step, tuple) else (step, ('00000',))
        if step not in ccs:
            fail(herc, f'job {name} step {step} did not run')
        if ccs[step] not in ok:
            fail(herc, f'job {name} step {step} ended CC {ccs[step]}')
        shown.append(f'{step} {ccs[step]}')
    log(f'  {name} ended, ' + ', '.join(shown))


def brexx_job(name, title, rexx, group=None):
    return f"""{jobcard(name, title, group)}
//REXX     EXEC PGM=IKJEFT01,PARM='BREXX EXEC'
//EXEC     DD DATA,DLM=##
{rexx.strip()}
##
{BREXX_DDS}
"""


def check_hercules(herc, expected):
    """Check the Hercules that is running against HERCULES_REF.

    The banner reads 'HHC01413I Hercules version <v>-g<sha>'. The DASDs are
    compressed CCKD, so a build without zlib or bzip2 cannot read them;
    only the startup lists the features ('HHC01417I With    ZLIB support'),
    --version does not.
    """
    if not wait_for_string('HHC01413I', 60):
        fail(herc, 'no Hercules version banner (HHC01413I)')
    time.sleep(3)   # the feature list follows the banner
    log_text = read_log()
    banner = next(l for l in log_text.splitlines() if 'HHC01413I' in l)
    log(f'  {banner.strip()}')
    m = re.search(r'-g([0-9a-f]{7,})', banner)
    if expected and not (m and expected.startswith(m.group(1))):
        fail(herc, f'Hercules is not at {expected}')
    for feature in ('ZLIB support', 'CCKD BZIP2 support'):
        if not re.search(r'HHC01417I With\s+' + feature, log_text):
            fail(herc, f'Hercules was built without {feature}')


def read_load_modules(herc, name, modules):
    """AMBLIST text of load modules, as bytes: [(dsn, member)] -> [bytes].

    The job prints to PRINTER; the TEXT records of each listing are the hex
    dump of the module, which is decoded and returned.
    """
    steps = ''.join(f"""//AMB{i}     EXEC PGM=AMBLIST
//SYSPRINT DD SYSOUT=*
//LIB      DD DISP=SHR,DSN={dsn}
//SYSIN    DD *
 LISTLOAD DDN=LIB,MEMBER={member},OUTPUT=MODLIST
/*
""" for i, (dsn, member) in enumerate(modules, 1))
    jcl = f"{jobcard(name, 'AMBLIST')}\n{steps}"
    try:
        offset = os.path.getsize(PRINTER)
    except FileNotFoundError:
        offset = 0
    run_job(herc, name, lambda: submit_ascii(jcl),
            [f'AMB{i}' for i in range(1, len(modules) + 1)])
    end = '*END OF LOAD MODULE LISTING'
    text = ''
    start = time.time()
    while time.time() - start < 60:     # JES2 prints a job after it has ended
        with open(PRINTER, 'r', errors='replace') as f:
            f.seek(offset)
            text = f.read()
        if text.count(end) >= len(modules):
            break
        time.sleep(2)
    else:
        fail(herc, f'{name}: AMBLIST listings not printed')
    hexline = re.compile(r'^\s*[0-9A-F]{6}\s{2,}((?:[0-9A-F]{2,8}\s*)+)$')
    out = []
    for part in re.split(r'(?m)^[\f ]*LISTLOAD .*$', text)[1:]:
        digits, in_text = '', False
        for line in part.splitlines():
            line = line.lstrip('\f')
            if line.startswith('RECORD#'):
                in_text = 'T E X T' in line
            elif in_text:
                m = hexline.match(line)
                if m:
                    digits += re.sub(r'\s', '', m.group(1))
        out.append(bytes.fromhex(digits))
    if len(out) != len(modules) or not all(out):
        log(f'  AMBLIST parts: {[len(o) for o in out]} bytes, '
            f'{text.count("LISTLOAD")} LISTLOAD, {text.count("T E X T")} TEXT')
        for l in text.splitlines()[:12]:
            log(f'  | {l!r}')
        fail(herc, f'{name}: could not read the AMBLIST listings')
    return out


def rakf_content(herc, name):
    """What the installed ICHSFR00 and ICHSEC00 contain. The SMP return code
    says nothing about it, so the members are read.

    ICHSFR00 (SYS1.LPALIB) holds the message text 'RAKF0012 UNDEFINED CLASS'
    that 2.0.0 issues for a class missing from the class descriptor table.
    ICHSEC00 (SYS1.LINKLIB) is that table (CJYRCVT): the entry JESSPOOL is
    length byte 8, then the name. Returns the facts and the two lengths.
    """
    sfr, sec = read_load_modules(herc, name, [('SYS1.LPALIB', 'ICHSFR00'),
                                              ('SYS1.LINKLIB', 'ICHSEC00')])
    ebc = lambda t: t.encode('cp037')
    return {
        'ICHSFR00 has UNDEFINED CLASS': ebc('UNDEFINED CLASS') in sfr,
        'ICHSFR00 has RAKF0012': ebc('RAKF0012') in sfr,
        'ICHSEC00 has CDT entry X\'08\' JESSPOOL': b'\x08' + ebc('JESSPOOL') in sec,
        # ICHSEC00 carries the level of the RAKF it is: 'RAKF V2R1M0 from
        # https://github.com/mvslovers/RAKF', read from the base image in CI
        # run 51965111681. Any other level fails the build.
        f'ICHSEC00 is RAKF {RAKF_LEVEL}': ebc(f'RAKF {RAKF_LEVEL} from') in sec,
    }, len(sfr), len(sec)


def check_rakf_content(herc, name):
    facts, sfr_len, sec_len = rakf_content(herc, name)
    for what, found in facts.items():
        log(f'  {what}: {"yes" if found else "NO"}')
    if not all(facts.values()):
        fail(herc, 'the RAKF of the base image has not the content the checks expect')
    return sfr_len, sec_len


def check_running_rakf(herc, name, sfr_len, sec_len):
    """What the running MVS has in storage: the RAKF of the base image, after
    an IPL of the image itself.

    CVT+X'F8' (CVTSAF) points to the SAFV, whose word at +12 is the address
    of ICHSFR00 (the LOAD in ICHSEC00); CVT+X'3E0' (CVTRAC) points to the
    RCVT, whose word at +48 (RCVTISTL) is the address of CJYRCVT's area,
    the class descriptor table among it. The message RCVT WAS PROCESSED
    SUCCESSFULLY of ICHSEC00 is no help: it has no route code, the old
    ICHSEC00 has it as well and neither shows on the console log.
    """
    rexx = f"""
/* REXX - the RAKF in storage */
cvt = c2d(storage(10, 4))
saf = c2d(storage(d2x(cvt + 248), 4))
sfr = c2d(storage(d2x(saf + 12), 4))
rac = c2d(storage(d2x(cvt + 992), 4))
cdt = c2d(storage(d2x(rac + 48), 4))
a = ''
DO i = 0 TO {sfr_len} - 1 BY 512
  a = a || storage(d2x(sfr + i), MIN(512, {sfr_len} - i))
END
b = ''
DO i = 0 TO {sec_len} - 1 BY 512
  b = b || storage(d2x(cdt + i), MIN(512, {sec_len} - i))
END
s1 = pos('UNDEFINED CLASS', a) > 0
s2 = pos('RAKF0012', a) > 0
s3 = pos(x2c('08') || 'JESSPOOL', b) > 0
r = 'RAKFRUN UNDEF=' || word('NO YES', 1 + s1)
r = r 'R12=' || word('NO YES', 1 + s2)
r = r 'CDT=' || word('NO YES', 1 + s3)
say r
"""
    try:
        offset = os.path.getsize(PRINTER)
    except FileNotFoundError:
        offset = 0
    run_job(herc, name, lambda: submit_ascii(brexx_job(name, 'RAKF IN STORAGE', rexx)),
            ['REXX'])
    pat = re.compile(r'RAKFRUN UNDEF=(YES|NO) R12=(YES|NO) CDT=(YES|NO)')
    m = None
    start = time.time()
    while not m and time.time() - start < 60:   # JES2 prints a job after it has ended
        time.sleep(2)
        with open(PRINTER, 'r', errors='replace') as f:
            f.seek(offset)
            m = pat.search(f.read())
    if not m:
        fail(herc, f'{name}: no result line')
    facts = dict(zip(('ICHSFR00 in storage has UNDEFINED CLASS',
                      'ICHSFR00 in storage has RAKF0012',
                      'CDT in storage has X\'08\' JESSPOOL'), m.groups()))
    for what, found in facts.items():
        log(f'  {what}: {found.lower()}')
    if set(facts.values()) != {'YES'}:
        fail(herc, 'the running MVS does not have the RAKF of the base image in storage')


def write_httpprm0(herc):
    log('Writing SYS2.PARMLIB(HTTPPRM0)...')
    jcl = f"""{jobcard('HTTPPRM', 'HTTPPRM0')}
//WRITE    EXEC PGM=IEBGENER
//SYSUT1   DD DATA,DLM=@@
{HTTPPRM0.strip()}
@@
//SYSUT2   DD DISP=SHR,DSN=SYS2.PARMLIB(HTTPPRM0)
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
"""
    run_job(herc, 'HTTPPRM', lambda: submit_ascii(jcl), ['WRITE'])


def add_autostart(herc):
    log('Adding S UFSD / S HTTPD / S FTPD to SYS1.PARMLIB(COMMND00)...')
    rexx = """
/* REXX - append UFSD, HTTPD and FTPD autostart to COMMND00 */
ADDRESS TSO
"ALLOC F(CFG) DA('SYS1.PARMLIB(COMMND00)') SHR REUSE"
"EXECIO * DISKR CFG (STEM LINE. FINIS"
have_ufsd = 0
have_httpd = 0
have_ftpd = 0
DO i = 1 TO line.0
  IF POS('S UFSD', line.i) > 0 THEN have_ufsd = 1
  IF POS('S HTTPD', line.i) > 0 THEN have_httpd = 1
  IF POS('S FTPD', line.i) > 0 THEN have_ftpd = 1
END
IF have_ufsd = 0 THEN DO
  n = line.0 + 1; line.n = "COM='S UFSD'"; line.0 = n
END
IF have_httpd = 0 THEN DO
  n = line.0 + 1; line.n = "COM='S HTTPD'"; line.0 = n
END
IF have_ftpd = 0 THEN DO
  n = line.0 + 1; line.n = "COM='S FTPD'"; line.0 = n
END
"EXECIO" line.0 "DISKW CFG (STEM LINE. FINIS"
"FREE F(CFG)"
EXIT 0
"""
    run_job(herc, 'AUTOSTRT',
            lambda: submit_ascii(brexx_job('AUTOSTRT', 'AUTOSTART', rexx)),
            ['REXX'])


def raise_dmn1_mpl(herc):
    """DMN=1,CNSTR=(1,50,1) -> (10,50,1) in SYS1.PARMLIB(IEAIPS00).

    With a minimum MPL of 1 the SRM keeps swappable domain-1 address
    spaces (batch and, with no IEAICS, the started tasks) swapped out for
    about 30 s after the IPL: FTPD sat between FTPD001I READY and its
    first accept(), SETPFKEY before its first instruction. Measured by
    ftpd (ftpd#176): SET IPS to a copy with a minimum of 10 released both
    within a second, re-applying the minimum of 1 did not. Takes effect
    at the next IPL, i.e. in every container started from the image.
    """
    log('Raising domain 1 minimum MPL in SYS1.PARMLIB(IEAIPS00) to 10...')
    rexx = """
/* REXX - DMN=1 minimum MPL 1 -> 10, columns after it unchanged */
ADDRESS TSO
"ALLOC F(IPS) DA('SYS1.PARMLIB(IEAIPS00)') SHR REUSE"
"EXECIO * DISKR IPS (STEM LINE. FINIS"
old = 'DMN=1,CNSTR=(1,50,1) '
hit = 0
DO i = 1 TO line.0
  IF LEFT(line.i, LENGTH(old)) = old THEN DO
    line.i = 'DMN=1,CNSTR=(10,50,1)' || SUBSTR(line.i, LENGTH(old) + 1)
    hit = hit + 1
  END
END
IF hit <> 1 THEN EXIT 8
"EXECIO" line.0 "DISKW IPS (STEM LINE. FINIS"
"FREE F(IPS)"
EXIT 0
"""
    run_job(herc, 'IPSDMN1',
            lambda: submit_ascii(brexx_job('IPSDMN1', 'IEAIPS00 DMN1', rexx)),
            ['REXX'])


def setup_rakf(herc):
    """RAKF users for FTPD and HTTPD, FTPAUTH, and the mvsMF console profile.

    Both servers drop from STC (operations authority) to their own user
    at startup; without that user RAKF answers RAKF0004 and the server
    keeps running as STC (FTPD004W / HTTPD004W). ftpd's
    docs/FTPD_RAKF_SETUP.md and httpd's docs/installation.md (section 8).

    The group of the users is STARTED, not USER and not STCGROUP. Since
    RAKF the USERS entry of a started task decides its group (before,
    the entry only had to exist), and FACILITY SVC244 gives no READ to group
    USER, so in group USER HTTPD ends with HTTPD012E
    (no APF authorization) and FTPD runs on with APF SETUP FAILED RC=4.
    STCGROUP is no option, it holds ALTER on DATASET *. The base's PROFILES
    gives FACILITY SVC244 READ to STARTED (and to UFSROOT); the build edits
    no PROFILES. The operations authority stays N, so neither can
    log in as an operator.

    The users FTPD and HTTPD come with the base image, in group STARTED.
    Their password is set with ALTUSER, which writes the hash into the USERS
    record (RAKF 2.1.0 has no SYS1.SECURE.SHADOW). The profiles are not
    edited: the base has them, and the check reads them.
    Both need the RAKFADM group; IBMUSER's default group ADMIN has no
    access to SYS1.SECURE.*. RAKF also wants the SPECIAL authority
    (column 30 of the basic record, column 9 = 1) for ADDUSER and the other
    administration commands. The table of the 4.1.2 base already gives
    IBMUSER and MVSCE01 that flag: the build checks it and leaves USERS as
    it is. Writing the table back was tried and the reload rejected it
    (RAKFUIDS2), so USERS is not written here.

    Both sign on with PASSCHK=NO and never use the password, so it is
    random and not kept. check_no_passwords checks that neither password is
    in the finished image. FTPAUTH is granted to ADMIN and USER (READ), not
    to STARTED, so the FTPD user itself cannot log in over FTP. One step per
    user, so each ALTUSER has a condition code of its own. ALTUSER changes
    the table on disk only; the new passwords are active after S RAKFUSER,
    which the build runs after the ALTUSERS job.
    """
    log('Setting up RAKF (users FTPD and HTTPD, facility FTPAUTH)...')
    alphabet = string.ascii_uppercase + string.digits
    pws = {u: secrets.choice(string.ascii_uppercase)
              + ''.join(secrets.choice(alphabet) for _ in range(7))
           for u in ('FTPD', 'HTTPD')}
    rexx = """
/* REXX - SPECIAL (col 30) of the basic records of IBMUSER and MVSCE01,
   and the group STARTED of the basic records of FTPD and HTTPD */
ADDRESS TSO
"ALLOC F(USR) DA('SYS1.SECURE.CNTL(USERS)') SHR REUSE"
"EXECIO * DISKR USR (STEM IN. FINIS"
"FREE F(USR)"
found = ''
started = ''
DO i = 1 TO in.0
  l = LEFT(in.i, 80)
  IF LEFT(l, 1) = '*' THEN ITERATE
  IF SUBSTR(l, 9, 1) <> '1' THEN ITERATE
  u = STRIP(LEFT(l, 8))
  IF (u = 'IBMUSER') | (u = 'MVSCE01') THEN DO
    IF SUBSTR(l, 30, 1) = 'Y' THEN found = found u
    ELSE SAY 'NO SPECIAL FLAG FOR' u
  END
  IF (u = 'FTPD') | (u = 'HTTPD') THEN DO
    IF SUBSTR(l, 10, 7) = 'STARTED' THEN started = started u
    ELSE SAY 'NOT IN GROUP STARTED:' u
  END
END
IF POS('IBMUSER', found) = 0 | POS('MVSCE01', found) = 0 THEN EXIT 8
IF POS('FTPD', started) = 0 | POS('HTTPD', started) = 0 THEN EXIT 8
EXIT 0
"""
    run_job(herc, 'USRCHK',
            lambda: submit_ascii(brexx_job('USRCHK', 'USERS SPECIAL CHECK', rexx,
                                           'RAKFADM')),
            ['REXX'])
    since = len(read_log())
    console(herc, 'RAKFUSR', 'S RAKFUSER')
    if not wait_for_string('RAKFUIDS4  USER TABLE UPDATED', START_TIMEOUT, since):
        fail(herc, 'RAKF reload: RAKFUIDS4  USER TABLE UPDATED not seen')

    steps = ''.join(f"""//ALT{u:<5} EXEC PGM=IKJEFT01,REGION=4096K
//SYSPRINT DD  SYSOUT=*
//SYSTERM  DD  SYSOUT=*
//SYSIN    DD  DUMMY
//SYSTSPRT DD  SYSOUT=*
//SYSTSIN  DD  *
 ALTUSER {u} PASSWORD({pw})
/*
""" for u, pw in pws.items())
    jcl = f"""{jobcard('ALTUSERS', 'ALTUSER FTPD HTTPD', 'RAKFADM')}
{steps}"""
    run_job(herc, 'ALTUSERS', lambda: submit_ascii(jcl),
            [f'ALT{u}' for u in pws])
    # ALTUSER changes the table on disk; the new passwords are active after
    # S RAKFUSER (ALTUSER says so). Without the reload the login check below
    # meets the old password and gets 530 Login incorrect, which says nothing
    # about FTPAUTH.
    since = len(read_log())
    console(herc, 'RAKFUSR', 'S RAKFUSER')
    if not wait_for_string('RAKFUIDS4  USER TABLE UPDATED', START_TIMEOUT, since):
        fail(herc, 'RAKF reload after ALTUSER: RAKFUIDS4  USER TABLE UPDATED not seen')

    # The facility profiles the servers and mvsMF need are in the table of
    # the base image already (FTPAUTH, SVC244, MVSMF.CONSOLE). The job checks
    # them and writes nothing: the first build that ran the profile steps
    # found FTPAUTH defined already. The REXX always ends RC 0; the check is
    # below, so the lines it prints are in the log either way.
    rexx = """
/* REXX - the facility profiles the servers and mvsMF need */
ADDRESS TSO
"ALLOC F(PRF) DA('SYS1.SECURE.CNTL(PROFILES)') SHR REUSE"
"EXECIO * DISKR PRF (STEM IN. FINIS"
"FREE F(PRF)"
ftpauth = 0
svc244 = 0
console = 0
DO i = 1 TO in.0
  l = LEFT(in.i, 80)
  IF POS('FACILITYFTPAUTH', l) = 1 THEN DO
    ftpauth = 1
    SAY 'PRFDUMP' i LENGTH(in.i) l
  END
  IF POS('FACILITYSVC244', l) = 1 THEN DO
    svc244 = 1
    SAY 'PRFDUMP' i LENGTH(in.i) l
  END
  IF POS('FACILITYMVSMF.CONSOLE', l) = 1 THEN DO
    console = 1
    SAY 'PRFDUMP' i LENGTH(in.i) l
  END
END
SAY 'PRFDUMP RECORDS' in.0 'FTPAUTH' ftpauth 'SVC244' svc244 'CONSOLE' console
EXIT 0
"""
    try:
        offset = os.path.getsize(PRINTER)
    except FileNotFoundError:
        offset = 0
    run_job(herc, 'PRFCHK',
            lambda: submit_ascii(brexx_job('PRFCHK', 'FACILITY PROFILES CHECK', rexx,
                                           'RAKFADM')),
            ['REXX'])
    text = ''
    start = time.time()
    while time.time() - start < 60:     # JES2 prints a job after it has ended
        with open(PRINTER, 'r', errors='replace') as f:
            f.seek(offset)
            text = f.read()
        if 'PRFDUMP RECORDS' in text:
            break
        time.sleep(2)
    for line in text.splitlines():
        if 'PRFDUMP' in line:
            log(f'  | {line.rstrip()}')
    m = re.search(r'PRFDUMP RECORDS \d+ FTPAUTH (\d) SVC244 (\d) CONSOLE (\d)', text)
    if not m or m.groups() != ('1', '1', '1'):
        fail(herc, 'the base image lacks a facility profile the servers need '
                   '(FTPAUTH, SVC244, MVSMF.CONSOLE)')
    log('  facility profiles FTPAUTH, SVC244 and MVSMF.CONSOLE are in the base image')
    return pws


def check_identity(herc, name, since, ready):
    """No RAKF0004 but the probe user's, no <name>004W, no HTTPD012E (for
    HTTPD) and <name>002I present.

    HTTPD logs its reserved test user HTTPPRB at every start (HTTPD 4.5.1
    and later); RAKF refuses it, and that refusal is the expected RAKF0004.
    Any other RAKF0004 line fails the build, whichever user it names.

    Checked once <ready> has appeared, so the startup lines are all in.
    """
    if not wait_for_string(ready, START_TIMEOUT, since):
        fail(herc, f'{name} not ready ({ready} not seen)')
    started = read_log()[since:]
    for line in started.splitlines():
        if 'RAKF0004' in line and 'HTTPPRB' not in line:
            fail(herc, f'{name} start reports RAKF0004: {line.strip()}')
    if f'{name}004W' in started:
        fail(herc, f'{name} start reports {name}004W')
    if f'{name}012E' in started:
        fail(herc, f'{name} start reports {name}012E (no APF authorization)')
    if f'{name}002I AUTHORIZED BY' not in started:
        fail(herc, f'no {name}002I AUTHORIZED BY line')
    log(f'  {name}: no RAKF0004 other than the probe HTTPPRB, '
        f'no {name}004W, no {name}012E, {name}002I present')


def console(herc, name, *commands):
    rexx = 'ADDRESS CONSOLE\n' + '\n'.join(f"'{c}'" for c in commands)
    run_job(herc, name, lambda: submit_ascii(brexx_job(name, name, rexx)),
            ['REXX'])


def start_stc(herc, name, msgid, expected):
    """Start an STC, wait for its banner and check the version it names.

    Both banners read '<msgid> <name> <version> (<commit>) STARTING', with
    the version in upper case.
    """
    since = len(read_log())
    console(herc, 'START' + name[:3], f'S {name}')
    if not wait_for_string(f'{msgid} {name} ', START_TIMEOUT, since):
        fail(herc, f'{name} did not start ({msgid} not seen)')
    line = next(l for l in read_log()[since:].splitlines() if msgid in l)
    log(f'  {line.strip()}')
    if expected and f'{msgid} {name} {expected.upper()} ' not in line:
        fail(herc, f'{name} is not at level {expected}')


def check_ftpd(herc, expected, since, ftpd_pw):
    """FTPD001I READY only follows a successful bind; then log in for real."""
    want = f'FTPD001I FTPD {expected.upper()} READY' if expected else 'FTPD001I'
    if not wait_for_string(want, START_TIMEOUT, since):
        fail(herc, f'FTPD not ready ({want} not seen)')
    log(f'  {want}')
    started = read_log()[since:]
    # FTPD 1.3.3+ logs in the probe user ?FTPDPRB at every start; RAKF must
    # refuse it, and that refusal is the expected RAKF0004 (ftpd docs,
    # installation.md step 9). Any other RAKF0004 is still a failure.
    for line in started.splitlines():
        if 'RAKF0004' in line and 'USER:?FTPDPRB' not in line:
            fail(herc, f'FTPD start reports RAKF0004: {line.strip()}')
    for bad in ('FTPD004W', 'FTPD004E', 'APF SETUP FAILED'):
        if bad in started:
            fail(herc, f'FTPD start reports {bad}')
    # FTPD 1.3.4 names the identity RAKF gave the started task as
    # '<user>/<group>' (ftpd docs, step 9); the base image maps FTPD to
    # group STARTED, so the user must be FTPD.
    ident = next((l for l in started.splitlines()
                  if 'FTPD004I STC RUNS AS ' in l), None)
    if ident is None or 'FTPD004I STC RUNS AS FTPD/' not in ident:
        fail(herc, f'FTPD did not run as FTPD (FTPD004I: {ident})')
    log(f'  {ident.strip()}; no RAKF0004 other than the probe, '
        'no FTPD004W, no APF SETUP FAILED')
    try:
        with ftplib.FTP() as ftp:
            ftp.connect('127.0.0.1', FTP_PORT, timeout=30)
            welcome = ftp.getwelcome()
            ftp.login(USER, PASSWORD)
            pwd = ftp.pwd()
    except Exception as e:  # noqa: BLE001 - any failure fails the build
        fail(herc, f'FTP login as {USER} failed: {e}')
    log(f'  FTP login as {USER}: {welcome!r}, PWD {pwd!r}')
    try:
        with ftplib.FTP() as ftp:
            ftp.connect('127.0.0.1', FTP_PORT, timeout=30)
            ftp.login('FTPD', ftpd_pw)
        fail(herc, 'FTPAUTH let the FTPD user log in')
    except ftplib.error_perm as e:
        # 530 Login incorrect is the answer to a wrong password, given before
        # FTPAUTH is looked at; only the FTPAUTH refusal proves the facility.
        if 'Not authorized for FTP access' not in str(e):
            fail(herc, f'FTP login as FTPD: expected the FTPAUTH refusal, got {e}')
        log(f'  FTP login as FTPD refused: {e}')
    except Exception as e:  # noqa: BLE001 - any failure fails the build
        fail(herc, f'FTP login as FTPD failed: {e}')


def check_mvsmf(herc, expected):
    log('Checking the running mvsMF level (/zosmf/info)...')
    if not wait_for_port(HTTP_PORT, timeout=60):
        fail(herc, f'HTTPD is not listening on port {HTTP_PORT}')
    req = urllib.request.Request(f'http://127.0.0.1:{HTTP_PORT}/zosmf/info')
    cred = base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode()
    req.add_header('Authorization', f'Basic {cred}')
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            info = json.loads(resp.read().decode())
    except Exception as e:  # noqa: BLE001 - any failure fails the build
        fail(herc, f'mvsMF version probe failed: {e}')
    version = info.get('zosmf_full_version', '')
    log(f'  mvsMF {version}')
    if version.endswith('-dev'):
        fail(herc, f'mvsMF {version} is a development build, not a release')
    if expected and version.upper() != expected.upper():
        fail(herc, f'mvsMF reports {version}, expected {expected}')


def check_console_route(herc):
    log('Checking the console route (/zosmf/restconsoles/v1/log)...')
    url = f'http://127.0.0.1:{HTTP_PORT}/zosmf/restconsoles/v1/log'
    try:
        urllib.request.urlopen(url, timeout=30)
        fail(herc, 'console route answers without a login')
    except urllib.error.HTTPError as e:
        if e.code != 401:
            fail(herc, f'console route without a login answers {e.code}, expected 401')
    req = urllib.request.Request(url)
    cred = base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode()
    req.add_header('Authorization', f'Basic {cred}')
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            code = resp.status
    except urllib.error.HTTPError as e:
        code = e.code
    if code != 200:
        fail(herc, f'console route with a login answers {code}, expected 200')
    log('  401 without a login, 200 for IBMUSER')


SHUTDOWN_RC = '/MVSCE/SCRIPTS/SHUTDOWN.RC'
# One command per pause: of two lines typed into the 3215-C console within
# the same second, MVS acts on the second only (measured: /P FTPD then
# /P HTTPD stopped HTTPD alone, /P FTPD then /D T only displayed the time).
STOP_SERVERS = """* Stopping FTPD, HTTPD and UFSD (added by mvslovers/mvs-docker)
/P FTPD
pause 1
/P HTTPD
pause 3
/P UFSD
pause 3
"""


# SHUTDOWN.RC's poweroff (stopall, sysclear, quit) is armed on
# "HHC00814I Processor CP00/CP01: SIGP Stop", which only a second CPU
# produces; with this image's NUMCPU 1 MVS stopped in wait CCC and
# Hercules ran on. TK5 arms its poweroff on the wait state itself; this
# one only on MVS/CE's wait CCC after QUIESCE, not on a crash's wait code.
POWEROFF_RULE = """hao tgt HHC00809I Processor CP00: disabled wait state 000A0000 00000CCC
hao cmd script SCRIPTS/poweroff
"""


def patch_shutdown_rc():
    """P FTPD / P HTTPD / P UFSD in MVS/CE's SCRIPTS/SHUTDOWN.RC.

    SHUTDOWN and SHUTFAST end in this Hercules script. It stops TSO,
    VTAM and JES2's devices but not the servers, and with those still up
    JES2 never says $HASP099 ALL AVAILABLE FUNCTIONS COMPLETE, which is
    what its hao rule waits for to $PJES2: the shutdown stopped after
    HALT NET. The stops go in once logons are refused, FTPD and HTTPD
    before UFSD; a server that is not running only answers IEE341I.
    """
    with open(SHUTDOWN_RC, newline='') as f:
        s = f.read()
    anchor = '/MODIFY TSO,USERMAX=0\npause 2\n'
    rules = 'hao cmd script SCRIPTS/poweroff\n'
    if s.count(anchor) != 1 or s.count(rules) != 2:
        log(f'ERROR: {SHUTDOWN_RC}: not the expected script')
        sys.exit(1)
    s = s.replace(anchor, anchor + STOP_SERVERS)
    i = s.rindex(rules) + len(rules)
    s = s[:i] + POWEROFF_RULE + s[i:]
    with open(SHUTDOWN_RC, 'w', newline='') as f:
        f.write(s)
    log(f'{SHUTDOWN_RC}: P FTPD / P HTTPD / P UFSD and a 1-CPU poweroff rule added')


def start_hercules(session):
    """IPL MVS in a new Hercules process; its log is /tmp/hercules-build-<session>.log."""
    global LOGFILE
    LOGFILE = f'/tmp/hercules-build-{session}.log'
    log(f'Starting Hercules (session {session})...')
    # stdin stays open: at EOF on stdin a --daemon Hercules shuts down
    # unless a CPU happens to be started (see entrypoint.sh), and the
    # shutdown below types 'quit' into it.
    herc = subprocess.Popen(
        ['hercules', '-f', 'conf/local.cnf', '-r', 'conf/mvsce.rc', '--daemon'],
        stdin=subprocess.PIPE, stdout=open(LOGFILE, 'w'),
        stderr=subprocess.STDOUT, cwd='/MVSCE')

    check_hercules(herc, os.environ.get('HERCULES_REF'))

    log('Waiting for MVS IPL ($HASP426)...')
    if not wait_for_string('$HASP426'):
        fail(herc, 'MVS IPL timeout')
    for port in (ASCII_PORT, EBCDIC_PORT):
        if not wait_for_port(port):
            fail(herc, f'card reader port {port} not available')
    if not wait_for_string('INIT'):
        fail(herc, 'JES2 initiators not ready')
    log('MVS is up')
    time.sleep(5)
    return herc


def save_jes2_volumes():
    """Copy the JES2 volumes as they are before MVS is first IPLed."""
    os.makedirs(JES2_BACKUP, exist_ok=True)
    for name in JES2_VOLUMES:
        shutil.copy2(os.path.join(DASD_DIR, name), os.path.join(JES2_BACKUP, name))
    log(f'Saved the JES2 volumes {", ".join(JES2_VOLUMES)}')


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def ckd_geometry(path):
    """(heads, track length) of a plain CKD file, from its header."""
    with open(path, 'rb') as f:
        hdr = f.read(CKD_HEADER)
    if hdr[:8] != b'CKD_P370':
        log(f'ERROR: {path} is not a plain CKD file')
        sys.exit(1)
    return int.from_bytes(hdr[8:12], 'little'), int.from_bytes(hdr[12:16], 'little')


def track_used(track):
    """A track up to its end-of-track marker, the part the channel reads.

    The records follow the 5-byte track header, each with an 8-byte count
    field (KL at byte 5, DL at bytes 6 and 7). Hercules does not keep the
    bytes behind the marker when it packs a track, so a comparison of whole
    tracks would fail for bytes nothing reads. A track without a marker is
    compared whole.
    """
    pos = 5
    while pos + 8 <= len(track):
        if track[pos:pos + 4] == b'\xff\xff\xff\xff':
            return track[:pos + 4]
        pos += 8 + track[pos + 5] + 256 * track[pos + 6] + track[pos + 7]
    return track


def checkpoint_tracks(path):
    """The tracks (first, last) of SYS1.HASPCKPT on a plain CKD file.

    The data set's format 1 label is in the VTOC: its key is the data set
    name padded to 44 bytes, its data starts 44 bytes later with the format
    id '1', and its extents start at byte 105 of the 140-byte label. An
    extent is type, sequence, lower CC, lower HH, upper CC, upper HH.
    """
    heads, trklen = ckd_geometry(path)
    total = (os.path.getsize(path) - CKD_HEADER) // trklen
    key = CKPT_DSN.encode('cp037').ljust(44, b'\x40')
    with open(path, 'rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        labels = []
        pos = mm.find(key)
        while pos >= 0:
            if mm[pos + 44:pos + 45] == b'\xf1':
                labels.append(pos)
            pos = mm.find(key, pos + 1)
        if len(labels) != 1:
            log(f'ERROR: {len(labels)} format 1 labels of {CKPT_DSN} in {path}, expected 1')
            sys.exit(1)
        tracks = []
        for i in range(3):
            ext = mm[labels[0] + 105 + 10 * i:labels[0] + 115 + 10 * i]
            if ext[0] == 0:
                break
            first = int.from_bytes(ext[2:4], 'big') * heads + int.from_bytes(ext[4:6], 'big')
            last = int.from_bytes(ext[6:8], 'big') * heads + int.from_bytes(ext[8:10], 'big')
            if first > last or last >= total:
                log(f'ERROR: an extent of {CKPT_DSN} in {path} is outside the volume')
                sys.exit(1)
            tracks.append((first, last))
    if not tracks:
        log(f'ERROR: {CKPT_DSN} has no extent in {path}')
        sys.exit(1)
    return tracks


def restore_spool(name):
    """Put a volume back from its copy, whole, and compare the copy by hash."""
    src = os.path.join(JES2_BACKUP, name)
    dst = os.path.join(DASD_DIR, name)
    shutil.copyfile(src, dst)
    if sha256(src) != sha256(dst):
        log(f'ERROR: {name} differs from its copy after the restore')
        sys.exit(1)
    log(f'Restored {name} to its state before the build')


def restore_checkpoint(name):
    """Put back the tracks of SYS1.HASPCKPT on the checkpoint volume.

    The rest of the volume keeps the build's changes (SYS2.PARMLIB and the
    RAKF data sets). The tracks come from the copy of before the first IPL;
    the file is rewritten compressed and read back to verify it.
    """
    shutil.rmtree(RESTORE_DIR, ignore_errors=True)
    os.makedirs(RESTORE_DIR)
    base = os.path.join(RESTORE_DIR, 'base.ckd')
    cur = os.path.join(RESTORE_DIR, 'current.ckd')
    out = os.path.join(RESTORE_DIR, 'restored.cckd')
    back = os.path.join(RESTORE_DIR, 'back.ckd')
    decompressed(os.path.join(JES2_BACKUP, name), base)
    decompressed(os.path.join(DASD_DIR, name), cur)
    tracks = checkpoint_tracks(base)
    if tracks != checkpoint_tracks(cur):
        log(f'ERROR: {CKPT_DSN} is at other tracks in the build than before it')
        sys.exit(1)
    heads, trklen = ckd_geometry(base)
    if ckd_geometry(cur) != (heads, trklen):
        log(f'ERROR: {name} has another geometry than its copy')
        sys.exit(1)
    count = 0
    with open(base, 'rb') as b, open(cur, 'r+b') as c:
        for first, last in tracks:
            for t in range(first, last + 1):
                off = CKD_HEADER + t * trklen
                b.seek(off)
                data = b.read(trklen)
                if len(data) != trklen:
                    log(f'ERROR: short read of track {t} in the copy of {name}')
                    sys.exit(1)
                c.seek(off)
                c.write(data)
                count += 1
    subprocess.run(['ckd2cckd', '-q', '-r', cur, out], check=True)
    decompressed(out, back)
    with open(base, 'rb') as b, open(back, 'rb') as r, open(cur, 'rb') as c:
        for t in range((os.path.getsize(cur) - CKD_HEADER) // trklen):
            off = CKD_HEADER + t * trklen
            for other in (r, c, b):
                other.seek(off)
            ours = track_used(r.read(trklen))
            if ours != track_used(c.read(trklen)):
                log(f'ERROR: track {t} of {name} is not what was written')
                sys.exit(1)
            if any(first <= t <= last for first, last in tracks):
                if ours != track_used(b.read(trklen)):
                    log(f'ERROR: track {t} of {name} is not the copy of before the build')
                    sys.exit(1)
    shutil.copyfile(out, os.path.join(DASD_DIR, name))
    shutil.rmtree(RESTORE_DIR)
    log(f'Restored the {CKPT_DSN} tracks ({count} of {name}) to their state before the build')


def restore_jes2_volumes():
    """Put the JES2 state back as it was before the build (MVS is down).

    The spool goes back whole. On the checkpoint volume only the tracks of
    the checkpoint data set go back, so the checkpoint describes the spool
    from the copy. Then the copies are removed.
    """
    restore_spool('spool1.3350')
    restore_checkpoint('mvs000.3350')
    shutil.rmtree(JES2_BACKUP)
    log('The JES2 state is back to what it was before the first IPL')


def decompressed(src, dst):
    """Write a plain copy of a DASD file to dst (cckd2ckd for compressed ones)."""
    with open(src, 'rb') as f:
        head = f.read(8)
    if head == b'CKD_C370':
        subprocess.run(['cckd2ckd', '-q', src, dst], check=True)
    elif head == b'CKD_P370':
        shutil.copyfile(src, dst)
    else:
        log(f'ERROR: {src} is neither a CKD nor a compressed CKD file')
        sys.exit(1)


def scan_file(path, needles):
    """The needles found in the file (their names only, never the values)."""
    overlap = max(len(n) for n in needles) - 1
    found = set()
    tail = b''
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            data = tail + chunk
            for label, needle in needles.items():
                if needle in data:
                    found.add(label)
            tail = data[-overlap:] if overlap else b''
    return found


def check_no_passwords(pws):
    """Fail the build if a generated password is in any file of the image.

    The DASD files are read decompressed (they are CCKD); everything else
    as it is. The file names are logged, the passwords never.
    """
    needles = {}
    for user, pw in pws.items():
        needles[f'{user} EBCDIC'] = pw.encode('cp037')
        needles[f'{user} ASCII'] = pw.encode('ascii')
    os.makedirs(SCAN_DIR, exist_ok=True)
    hits = []
    for name in sorted(os.listdir(DASD_DIR)):
        src = os.path.join(DASD_DIR, name)
        dst = os.path.join(SCAN_DIR, name)
        decompressed(src, dst)
        if name in JES2_CANARY:
            if JES2_CANARY[name].encode('cp037') not in open(dst, 'rb').read():
                log(f'ERROR: {JES2_CANARY[name]} not found on {name}; the scan cannot read it')
                sys.exit(1)
        for label in scan_file(dst, needles):
            hits.append(f'{src}: {label}')
        os.remove(dst)
    os.rmdir(SCAN_DIR)
    skip = {'/proc', '/sys', '/dev', DASD_DIR}
    for top, dirs, files in os.walk('/'):
        dirs[:] = [d for d in dirs if os.path.join(top, d) not in skip]
        for name in files:
            path = os.path.join(top, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            for label in scan_file(path, needles):
                hits.append(f'{path}: {label}')
    if hits:
        for hit in hits:
            log(f'ERROR: a generated password is in {hit}')
        sys.exit(1)
    log(f'No generated password in any file of the image ({len(needles)} forms checked)')


def check_mvs000_config():
    """Fail the build if the finished checkpoint volume lacks the build's changes.

    Read from the decompressed volume: every card of SYS2.PARMLIB(HTTPPRM0)
    as written here (80-byte card images), and for FTPD and HTTPD a RAKF
    record in SYS1.SECURE.CNTL(USERS) with a password hash. The restore of
    the checkpoint must not take either away.
    """
    os.makedirs(SCAN_DIR, exist_ok=True)
    plain = os.path.join(SCAN_DIR, 'mvs000.ckd')
    decompressed(os.path.join(DASD_DIR, 'mvs000.3350'), plain)
    failed = False
    with open(plain, 'rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        for line in HTTPPRM0.splitlines():
            if not line.strip():
                continue
            if len(line) > 80:
                log('ERROR: a HTTPPRM0 card is longer than 80 columns')
                sys.exit(1)
            if mm.find(line.ljust(80).encode('cp037')) < 0:
                log(f'ERROR: SYS2.PARMLIB(HTTPPRM0) lacks the card {line.split("=")[0].strip()!r}')
                failed = True
        lo, hi = RAKF_HASH_COLS
        for user in ('FTPD', 'HTTPD'):
            prefix = (user.ljust(8) + '1' + 'STARTED').encode('cp037')
            seen = hashed = 0
            pos = mm.find(prefix)
            while pos >= 0:
                seen += 1
                if any(b not in (0x00, 0x40) for b in mm[pos + lo:pos + hi]):
                    hashed += 1
                pos = mm.find(prefix, pos + 1)
            if not seen:
                log(f'ERROR: no RAKF record of {user} in the image')
                sys.exit(1)
            if not hashed:
                log(f'ERROR: the RAKF record of {user} has no password hash')
                failed = True
    os.remove(plain)
    os.rmdir(SCAN_DIR)
    if failed:
        sys.exit(1)
    log('HTTPPRM0 and the password hashes of FTPD and HTTPD are in the image')


def purge_spool(herc):
    log('Purging the spool...')
    console(herc, 'PURGESPL', '$PS1-9999', '$PT1-9999', '$PJ1-9999')
    time.sleep(5)


def shutdown_mvs(herc, servers):
    """MVS/CE's own shutdown (SYS2.JCLLIB(SHUTFAST)), then quit Hercules.

    It stops JES2, runs Z EOD and QUIESCE, so the DASDs baked into the
    layer are consistent. MVS then sits in disabled wait CCC and Hercules
    is told to quit. servers: the started tasks SHUTDOWN.RC has to have
    stopped (patch_shutdown_rc).
    """
    log('Shutting down MVS (SHUTFAST)...')
    since = len(read_log())
    submit_ascii(f"""{jobcard('SHUTFAST', 'SHUTFAST')}
//SHUTFAST EXEC SHUTDOWN,TYPE='SHUTFAST'
""")
    if not wait_for_line('HHC00809I Processor CP00: disabled wait state 000A0000 00000CCC',
                         SHUTDOWN_TIMEOUT, since):
        fail(herc, 'SHUTFAST did not reach wait CCC (servers not stopped?)')
    for name in servers:
        if f'$HASP395 {name}' not in read_log()[since:]:
            fail(herc, f'SHUTFAST did not stop {name}')
    if servers:
        log(f'  {", ".join(servers)} stopped by SHUTDOWN.RC')
    log('MVS quiesced (wait CCC), quitting Hercules')
    herc.stdin.write(b'quit\n')
    # Hercules finishes its shutdown, but the process only exits once
    # stdin reaches EOF (measured with a742398074: 'Hercules terminated'
    # and then 300 s of nothing until SIGTERM).
    herc.stdin.close()
    try:
        herc.wait(timeout=SHUTDOWN_TIMEOUT)
        log('Hercules has quit')
    except subprocess.TimeoutExpired:
        log('WARNING: MVS did not shut down in time, stopping Hercules')
        dump_log_tail()
        herc.terminate()
        try:
            herc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            herc.kill()


def main():
    global START_TIME
    START_TIME = time.time()

    patch_shutdown_rc()
    save_jes2_volumes()

    # The base image carries its own RAKF (not installed here). Its content
    # is read from the system and checked against the facts the checks
    # have always required, and the running MVS must hold the same.
    herc = start_hercules(1)
    sfr_len, sec_len = check_rakf_content(herc, 'RAKFBASE')
    check_running_rakf(herc, 'RAKFRUN', sfr_len, sec_len)

    write_httpprm0(herc)
    add_autostart(herc)
    raise_dmn1_mpl(herc)
    pws = setup_rakf(herc)

    start_stc(herc, 'UFSD', 'UFSD000I', os.environ.get('UFSD_VERSION'))
    since = len(read_log())
    start_stc(herc, 'HTTPD', 'HTTPD000I', os.environ.get('HTTPD_VERSION'))
    check_identity(herc, 'HTTPD', since, 'HTTPD001I')
    check_mvsmf(herc, os.environ.get('MVSMF_VERSION'))
    check_console_route(herc)
    since = len(read_log())
    start_stc(herc, 'FTPD', 'FTPD000I', os.environ.get('FTPD_VERSION'))
    check_ftpd(herc, os.environ.get('FTPD_VERSION'), since, pws['FTPD'])

    # The servers stay up: SHUTFAST has to stop them (patch_shutdown_rc).
    purge_spool(herc)
    shutdown_mvs(herc, ['FTPD', 'HTTPD', 'UFSD'])

    # the printed job output (and the ALTUSER card) stays out of the image
    for name in os.listdir(os.path.dirname(PRINTER)):
        open(os.path.join(os.path.dirname(PRINTER), name), 'w').close()

    # MVS is down: the JES2 state goes back, then the finished image is
    # checked for the generated passwords and for the build's own changes
    restore_jes2_volumes()
    check_no_passwords(pws)
    check_mvs000_config()

    log('Done: UFSD, HTTPD, mvsMF and FTPD checked and set to autostart; RAKF from the base image.')


if __name__ == '__main__':
    main()
