#!/usr/bin/env python3
"""Refresh UFSD, HTTPD, mvsMF and FTPD on MVS/CE 4.1.2 and check its RAKF.

MVS/CE 4.1.2 installs UFSD, HTTPD, mvsMF and FTPD through MVP (not
started), including the STC procedures, the parmlib members and the UFS
disks. The load libraries of those products are replaced with the pinned
releases. RAKF is not replaced: the base image carries its own level, which
this script does not install. Its content is checked instead.

The MVP install provides everything this image needs apart from the load
modules themselves:

  UFSD.AUFSDLOD                UFSD load library (STEPLIB of the UFSD procs)
  HTTPD.LINKLIB                HTTPD load library, mvsMF lives in it too
  FTPD.AFTPDLOD                FTPD load library
  SYS2.PROCLIB(UFSD,UFSDCLNP)  STC procedures
  SYS2.PROCLIB(HTTPD)          STC procedure, incl. HASPCKPT/HASPACE1
  SYS2.PARMLIB(FTPDPRM0)       FTPD configuration, port 2121
  SYS2.PARMLIB(UFSDPRM0)       mounts /, /www, /tmp and the user homes
  UFSD.ROOT, HTTPD.WEBROOT,
  UFSD.SCRATCH, *.UFSHOME      the UFS disks

The build runs in one Hercules session, the IPL of the base image.

  1. Checks the RAKF of the base image by content, not by return code:
     ICHSFR00 in SYS1.LPALIB holds 'UNDEFINED CLASS' / 'RAKF0012', and
     ICHSEC00 in SYS1.LINKLIB (the class descriptor table) the entry
     JESSPOOL with length byte 8. Then checks the storage of the running
     MVS against the same content, found through the CVT.
  2. RECEIVEs the release XMITs from /tmp and IEBCOPYs their members, with
     replace, into the existing load libraries.
  3. Writes SYS2.PARMLIB(HTTPPRM0) in the form mvsMF documents, and
     SYS2.PROCLIB(FTPD) with the spool DDs FTPD's JES interface needs.
  4. Adds S UFSD / S HTTPD / S FTPD to SYS1.PARMLIB(COMMND00), and raises
     domain 1's minimum MPL in SYS1.PARMLIB(IEAIPS00) from 1 to 10.
  5. Sets up RAKF for the two servers that switch identity at startup:
     the users FTPD and HTTPD, as ftpd's docs/FTPD_RAKF_SETUP.md and
     httpd's docs/installation.md describe, the FTPAUTH facility, which
     only ADMIN may use, and the MVSMF.CONSOLE facility (RDEFINE, READ for
     IBMUSER only; HTTPPRM0 refuses routes whose profile is missing).
     RAKF takes the group of a started task from
     its USERS entry, and FACILITY SVC244 needs READ for that group, so both
     users are in STARTED (operations authority N), which gets READ on
     FACILITY SVC244 and nothing else; STCGROUP would hold ALTER on all data
     sets. In group USER HTTPD stops with HTTPD012E and FTPD runs without
     APF authorization.
     The base image already gives IBMUSER and MVSCE01 the SPECIAL flag in
     USERS, which RAKF requires for ALTUSER, PERMIT and the like; the build
     checks it and does not write USERS.
  6. Starts all three and checks what is actually running: the UFSD000I,
     HTTPD000I and FTPD000I banners against UFSD_VERSION / HTTPD_VERSION /
     FTPD_VERSION, no RAKF0004 / HTTPD004W / FTPD004W for either server,
     no HTTPD012E and no APF SETUP FAILED, FTPD004I,
     FTPD001I READY, an FTP login, FTPAUTH refusing the FTPD user, and
     /zosmf/info zosmf_full_version against MVSMF_VERSION (a release has no
     /zosmf/test), and the console route
     /zosmf/restconsoles/v1/log (401 without a login, 200 for IBMUSER).
     A build that installed nothing therefore fails instead of publishing
     the previous level.
 10. Adds P FTPD / P HTTPD / P UFSD to MVS/CE's SCRIPTS/SHUTDOWN.RC, purges
     the spool and shuts MVS down with MVS/CE's own SHUTFAST, the servers
     still running, so the build fails if the shutdown does not stop them.

The jobs print their output (MSGCLASS=A) to printers/prt00e.txt, whose
tail a failed build shows; the file is emptied at the end.

Run from /MVSCE with the DASDs at DASD/*.
"""
import base64
import ftplib
import json
import os
import re
import secrets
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

# (xmit file, job name, target load library)
MODULES = [
    ('/tmp/ufsd.xmit',  'UFSDRCV',  'UFSD.AUFSDLOD'),
    ('/tmp/httpd.xmit', 'HTTPDRCV', 'HTTPD.LINKLIB'),
    ('/tmp/mvsmf.xmit', 'MVSMFRCV', 'HTTPD.LINKLIB'),
    ('/tmp/ftpd.xmit',  'FTPDRCV',  'FTPD.AFTPDLOD'),
]

# The z/OSMF routes as mvsMF documents them (docs/installation.md, "Register
# the routes"). First match wins, so the specific routes precede /zosmf/*.
# The two endpoints that resolve the caller themselves are public, everything
# else needs a login and answers a bare 401 (no browser dialog) without one.
# RES_NOPROFILE=DENY refuses a RES= route whose RAKF profile is missing; the
# profile for the console route is defined in setup_rakf before HTTPD starts.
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

# MVP's procedure without its comment block, plus the HASPACE1 DD that
# FTPD's JES interface needs to read the spool (without it: IEC130I
# HASPACE1 DD STATEMENT MISSING). Both spool DDs as in SYS2.PROCLIB(HTTPD).
FTPD_PROC = """\
//FTPD     PROC M=FTPDPRM0,
//            D='SYS2.PARMLIB'
//*
//* FTPD - written by mvsce (mvslovers/mvs-docker)
//*
//FTPD     EXEC PGM=FTPD,REGION=8M,TIME=1440
//STEPLIB  DD  DISP=SHR,DSN=FTPD.AFTPDLOD
//SYSUDUMP DD  SYSOUT=*
//STDOUT   DD  SYSOUT=*
//STDERR   DD  SYSOUT=*
//FTPDPRM  DD  DSN=&D(&M),DISP=SHR,FREE=CLOSE
//HASPCKPT DD  DISP=SHR,DSN=SYS1.HASPCKPT,UNIT=3350,VOL=SER=MVS000
//HASPACE1 DD  DISP=SHR,DSN=SYS1.HASPACE,UNIT=3350,VOL=SER=SPOOL1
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


def cards(text):
    """JCL text as 80-byte EBCDIC card images."""
    return b''.join('{:80}'.format(l).encode('cp500')
                    for l in text.strip('\n').splitlines())


def pick_delimiter(data):
    """A DLM= value that does not start any 80-byte card of the payload."""
    heads = {data[i:i + 2] for i in range(0, len(data), 80)}
    for dlm in ('$$', '##', '@@', '%%', '++'):
        if dlm.encode('cp500') not in heads:
            return dlm
    raise RuntimeError('no usable in-stream delimiter for the XMIT')


def submit_ascii(jcl):
    """Submit JCL via the ASCII card reader."""
    with socket.create_connection(('127.0.0.1', ASCII_PORT)) as sock:
        sock.sendall(jcl.encode())


def submit_ebcdic(data):
    """Submit card images via the EBCDIC card reader (binary safe)."""
    with socket.create_connection(('127.0.0.1', EBCDIC_PORT)) as sock:
        sock.sendall(data)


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


def list_catalog(herc):
    """The catalog entries of the qualifiers the products install into.

    The base image's own library names are not known to this script; the
    install of UFSD failed on a library that 4.1.2 does not have. The listing
    goes into the build log, so the names are read from the image itself.
    """
    log('Listing the catalog entries of the product qualifiers...')
    levels = ('UFSD', 'FTPD', 'HTTPD', 'MVSMF', 'SYS2')
    steps = ''.join(f' LISTCAT LEVEL({lvl}) NONVSAM\n' for lvl in levels)
    jcl = f"""{jobcard('CATLIST', 'CATALOG LIST')}
//LIST     EXEC PGM=IDCAMS
//SYSPRINT DD SYSOUT=*
//SYSIN    DD *
{steps}/*
"""
    try:
        offset = os.path.getsize(PRINTER)
    except FileNotFoundError:
        offset = 0
    # IDCAMS ends RC 4 or 8 when a level has no entries; the listing is the
    # point here, so every such CC is accepted.
    run_job(herc, 'CATLIST', lambda: submit_ascii(jcl),
            [('LIST', ('00000', '00004', '00008'))])
    text = ''
    start = time.time()
    while time.time() - start < 60:     # JES2 prints a job after it has ended
        with open(PRINTER, 'r', errors='replace') as f:
            f.seek(offset)
            text = f.read()
        if text.count('IDC0001I') >= len(levels):
            break
        time.sleep(2)
    names = []
    for line in text.splitlines():
        if re.search(r'\b(NONVSAM|ALIAS|CLUSTER|PAGESPACE)\b', line) or 'IDC' in line:
            names.append(line.rstrip())
    log(f'  {len(names)} catalog lines from {len(levels)} levels:')
    for line in names[:200]:
        log(f'  | {line}')


def dump_procs(herc):
    """The DSN= and STEPLIB lines of the product procedures of the base image.

    The running UFSD is the one of the base's own procedure, and the install
    of a release into a library the procedure does not read changes nothing,
    so the library each procedure reads is printed into the build log.
    """
    log('Listing the STEPLIB of the product procedures...')
    rexx = """
/* REXX - the DSN and STEPLIB lines of the product procedures */
ADDRESS TSO
DO m = 1 TO 4
  mem = WORD('UFSD UFSDCLNP FTPD HTTPD', m)
  "ALLOC F(PRC) DA('SYS2.PROCLIB(" || mem || ")') SHR REUSE"
  IF RC <> 0 THEN DO
    SAY 'PROCDUMP' mem 'NOT ALLOCATED'
    ITERATE
  END
  "EXECIO * DISKR PRC (STEM P. FINIS"
  "FREE F(PRC)"
  DO i = 1 TO P.0
    t = P.i
    IF POS('DSN=', t) > 0 | POS('STEPLIB', t) > 0 THEN SAY 'PROCDUMP' mem i t
  END
END
SAY 'PROCDUMP END'
EXIT 0
"""
    try:
        offset = os.path.getsize(PRINTER)
    except FileNotFoundError:
        offset = 0
    run_job(herc, 'PROCDMP', lambda: submit_ascii(brexx_job('PROCDMP', 'PROCLIB DUMP', rexx,
                                                            'RAKFADM')),
            ['REXX'])
    text = ''
    start = time.time()
    while time.time() - start < 60:     # JES2 prints a job after it has ended
        with open(PRINTER, 'r', errors='replace') as f:
            f.seek(offset)
            text = f.read()
        if 'PROCDUMP END' in text:
            break
        time.sleep(2)
    lines = [l.rstrip() for l in text.splitlines() if 'PROCDUMP' in l]
    for line in lines[:80]:
        log(f'  | {line}')
    if 'PROCDUMP END' not in text:
        fail(herc, 'PROCDMP: the procedures were not listed')


def install_modules(herc, xmit, name, target):
    """RECEIVE an XMIT into a temporary library, copy it over target."""
    with open(xmit, 'rb') as f:
        data = f.read()
    if len(data) == 0 or len(data) % 80:
        fail(herc, f'{xmit}: {len(data)} bytes is not a card-image XMIT')
    dlm = pick_delimiter(data)
    log(f'Installing {os.path.basename(xmit)} ({len(data)} bytes) '
        f'into {target}...')

    head = f"""{jobcard(name, 'RECV ' + name[:-3])}
//RECV     EXEC PGM=RECV370,REGION=6144K
//STEPLIB  DD DSN=SYSC.LINKLIB,DISP=SHR
//RECVLOG  DD SYSOUT=*
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
//SYSUT1   DD DSN=&&SYSUT1,UNIT=SYSALLDA,VOL=SER=PUB001,
//            SPACE=(TRK,(250,250)),DISP=(NEW,DELETE,DELETE)
//SYSUT2   DD DSN=&&LOAD,UNIT=SYSALLDA,VOL=SER=PUB001,
//            SPACE=(TRK,(100,50,20)),DISP=(NEW,PASS,DELETE)
//XMITIN   DD DATA,DLM={dlm}
"""
    tail = f"""{dlm}
//COPY     EXEC PGM=IEBCOPY,COND=(0,NE)
//SYSPRINT DD SYSOUT=*
//IN       DD DSN=&&LOAD,DISP=(OLD,DELETE)
//OUT      DD DSN={target},DISP=OLD
//SYSUT3   DD UNIT=SYSALLDA,SPACE=(80,(60,45))
//SYSUT4   DD UNIT=SYSALLDA,SPACE=(256,(15,1)),DCB=KEYLEN=8
//SYSIN    DD *
  COPY OUTDD=OUT,INDD=((IN,R))
/*
"""
    run_job(herc, name, lambda: submit_ebcdic(cards(head) + data + cards(tail)),
            ['RECV', 'COPY'])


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


def write_ftpd_proc(herc):
    log('Writing SYS2.PROCLIB(FTPD)...')
    jcl = f"""{jobcard('FTPDPROC', 'FTPD PROC')}
//WRITE    EXEC PGM=IEBGENER
//SYSUT1   DD DATA,DLM=@@
{FTPD_PROC.strip()}
@@
//SYSUT2   DD DISP=SHR,DSN=SYS2.PROCLIB(FTPD)
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
"""
    run_job(herc, 'FTPDPROC', lambda: submit_ascii(jcl), ['WRITE'])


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


def dump_inventory(herc):
    """Read-only inventory of what the base image carries: the facility and
    STARTED lines of PROFILES, the USERS records, and the COMMND00 and
    IEASYS00 statements. Printed into the build log for the difference list;
    it changes nothing and checks nothing.
    """
    log('Listing the RAKF profiles, users and PARMLIB of the base image...')
    rexx = """
/* REXX - read-only inventory for the difference list */
ADDRESS TSO
"ALLOC F(PRF) DA('SYS1.SECURE.CNTL(PROFILES)') SHR REUSE"
"EXECIO * DISKR PRF (STEM P. FINIS"
"FREE F(PRF)"
DO i = 1 TO P.0
  t = P.i
  IF POS('FACILITY', t) > 0 | POS('STARTED', t) > 0 THEN SAY 'INV PRF' i t
END
"ALLOC F(USR) DA('SYS1.SECURE.CNTL(USERS)') SHR REUSE"
"EXECIO * DISKR USR (STEM U. FINIS"
"FREE F(USR)"
DO i = 1 TO U.0
  t = U.i
  /* basic (1) and connect (2) records only; the first 30 bytes, up to the
     SPECIAL flag; other records are not printed */
  IF SUBSTR(t, 9, 1) = '1' | SUBSTR(t, 9, 1) = '2' THEN DO
    t2 = LEFT(t, 30)
    SAY 'INV USR' i t2
  END
END
"ALLOC F(PRM) DA('SYS1.PARMLIB(COMMND00)') SHR REUSE"
"EXECIO * DISKR PRM (STEM C. FINIS"
"FREE F(PRM)"
DO i = 1 TO C.0
  t = C.i
  SAY 'INV CMD' i t
END
"ALLOC F(PRM) DA('SYS1.PARMLIB(IEASYS00)') SHR REUSE"
"EXECIO * DISKR PRM (STEM E. FINIS"
"FREE F(PRM)"
DO i = 1 TO E.0
  t = E.i
  SAY 'INV IEA' i t
END
SAY 'INV END'
EXIT 0
"""
    try:
        offset = os.path.getsize(PRINTER)
    except FileNotFoundError:
        offset = 0
    run_job(herc, 'INVDMP', lambda: submit_ascii(brexx_job('INVDMP', 'BASE INVENTORY', rexx,
                                                           'RAKFADM')),
            ['REXX'])
    text = ''
    start = time.time()
    while time.time() - start < 90:     # JES2 prints a job after it has ended
        with open(PRINTER, 'r', errors='replace') as f:
            f.seek(offset)
            text = f.read()
        if 'INV END' in text:
            break
        time.sleep(2)
    if 'INV END' not in text:
        fail(herc, 'INVDMP: the base inventory was not listed')
    log(f'  {len(text.splitlines())} printer lines read for the inventory')
    for line in text.splitlines():
        if 'INV ' in line:
            log(f'  | {line.strip()}')


def dump_users(herc, name):
    """The records of SYS1.SECURE.CNTL(USERS) as the RAKF reload reads them:
    the first records, and every record of the two users the build edits.
    Printed into the build log, so the format of the image's table is read
    from the image itself (RAKFUIDS2 rejected the table of the first run).
    """
    rexx = """
/* REXX - the USERS table as it is */
ADDRESS TSO
"ALLOC F(USR) DA('SYS1.SECURE.CNTL(USERS)') SHR REUSE"
"EXECIO * DISKR USR (STEM IN. FINIS"
n = in.0
SAY 'USERSDUMP RECORDS' n
DO i = 1 TO n
  l = in.i
  IF i <= 4 THEN SAY 'USERSDUMP' i LENGTH(l) l
  IF POS('IBMUSER', l) > 0 THEN SAY 'USERSDUMP' i LENGTH(l) l
  IF POS('MVSCE01', l) > 0 THEN SAY 'USERSDUMP' i LENGTH(l) l
END
"FREE F(USR)"
EXIT 0
"""
    try:
        offset = os.path.getsize(PRINTER)
    except FileNotFoundError:
        offset = 0
    run_job(herc, name, lambda: submit_ascii(brexx_job(name, 'USERS DUMP', rexx, 'RAKFADM')),
            ['REXX'])
    text = ''
    start = time.time()
    while time.time() - start < 60:     # JES2 prints a job after it has ended
        with open(PRINTER, 'r', errors='replace') as f:
            f.seek(offset)
            text = f.read()
        if 'USERSDUMP RECORDS' in text:
            break
        time.sleep(2)
    lines = [l.rstrip() for l in text.splitlines() if 'USERSDUMP' in l]
    log(f'  {name}: {len(lines)} lines')
    for line in lines[:60]:
        log(f'  | {line}')
    if 'USERSDUMP RECORDS' not in text:
        fail(herc, f'{name}: the USERS table was not dumped')


def setup_rakf(herc):
    """RAKF users for FTPD and HTTPD, FTPAUTH, and the mvsMF console profile.

    Both servers drop from STC (operations authority) to their own user
    at startup; without that user RAKF answers RAKF0004 and the server
    keeps running as STC (FTPD004W / HTTPD004W). ftpd's
    docs/FTPD_RAKF_SETUP.md and httpd's docs/installation.md (section 8).

    The group of the users is STARTED, not USER and not STCGROUP. Since
    RAKF the USERS entry of a started task decides its group (before,
    the entry only had to exist), and FACILITY SVC244 is granted to ADMIN
    and STCGROUP only in the image: in group USER HTTPD ends with HTTPD012E
    (no APF authorization) and FTPD runs on with APF SETUP FAILED RC=4.
    STCGROUP is no option, it holds ALTER on DATASET *. RAKF's own sample
    puts both users in STARTED with FACILITY SVC244 READ, and so does the
    PROFILES edit below. The operations authority stays N, so neither can
    log in as an operator.

    The users FTPD and HTTPD come with the base image, in group STARTED.
    Their password is set with ALTUSER (it goes to SYS1.SECURE.SHADOW);
    profiles are edited in SYS1.SECURE.CNTL(PROFILES).
    Both need the RAKFADM group; IBMUSER's default group ADMIN has no
    access to SYS1.SECURE.*. RAKF also wants the SPECIAL authority
    (column 30 of the basic record, column 9 = 1) for ADDUSER and the other
    administration commands. The table of the 4.1.2 base already gives
    IBMUSER and MVSCE01 that flag: the build checks it and leaves USERS as
    it is. Writing the table back was tried and the reload rejected it
    (RAKFUIDS2), so USERS is not written here.

    Both sign on with PASSCHK=NO and never use the password, so it is
    random and not kept. FTPAUTH is granted to ADMIN only, so the FTPD
    user itself cannot log in over FTP. One step per user, so each
    ALTUSER has a condition code of its own.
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
    return pws['FTPD']


def check_identity(herc, name, since, ready):
    """No RAKF0004 for the server, no <name>004W, no HTTPD012E (for HTTPD)
    and <name>002I present.

    Checked once <ready> has appeared, so the startup lines are all in.
    """
    if not wait_for_string(ready, START_TIMEOUT, since):
        fail(herc, f'{name} not ready ({ready} not seen)')
    started = read_log()[since:]
    if f'USER:{name}' in started:
        fail(herc, f'{name} start reports RAKF0004 for USER:{name}')
    if f'{name}004W' in started:
        fail(herc, f'{name} start reports {name}004W')
    if f'{name}012E' in started:
        fail(herc, f'{name} start reports {name}012E (no APF authorization)')
    if f'{name}002I AUTHORIZED BY' not in started:
        fail(herc, f'no {name}002I AUTHORIZED BY line')
    log(f'  {name}: no RAKF0004, no {name}004W, no {name}012E, '
        f'{name}002I present')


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
        if not str(e).startswith('530'):
            fail(herc, f'FTP login as FTPD: unexpected {e}')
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

    for xmit, _, _ in MODULES:
        if not os.path.exists(xmit):
            log(f'ERROR: {xmit} not found')
            sys.exit(1)
    patch_shutdown_rc()

    # The base image carries its own RAKF (not installed here). Its content
    # is read from the system and checked against the facts the checks
    # have always required, and the running MVS must hold the same.
    herc = start_hercules(1)
    sfr_len, sec_len = check_rakf_content(herc, 'RAKFBASE')
    check_running_rakf(herc, 'RAKFRUN', sfr_len, sec_len)

    list_catalog(herc)
    dump_procs(herc)
    dump_inventory(herc)

    # UFSD and HTTPD are installed but not started, so the libraries are
    # free for DISP=OLD.
    for xmit, name, target in MODULES:
        install_modules(herc, xmit, name, target)

    write_httpprm0(herc)
    write_ftpd_proc(herc)
    add_autostart(herc)
    raise_dmn1_mpl(herc)
    ftpd_pw = setup_rakf(herc)

    start_stc(herc, 'UFSD', 'UFSD000I', os.environ.get('UFSD_VERSION'))
    since = len(read_log())
    start_stc(herc, 'HTTPD', 'HTTPD000I', os.environ.get('HTTPD_VERSION'))
    check_identity(herc, 'HTTPD', since, 'HTTPD001I')
    check_mvsmf(herc, os.environ.get('MVSMF_VERSION'))
    check_console_route(herc)
    since = len(read_log())
    start_stc(herc, 'FTPD', 'FTPD000I', os.environ.get('FTPD_VERSION'))
    check_ftpd(herc, os.environ.get('FTPD_VERSION'), since, ftpd_pw)

    # The servers stay up: SHUTFAST has to stop them (patch_shutdown_rc).
    purge_spool(herc)
    shutdown_mvs(herc, ['FTPD', 'HTTPD', 'UFSD'])

    # the printed job output (and the ALTUSER card) stays out of the image
    for name in os.listdir(os.path.dirname(PRINTER)):
        open(os.path.join(os.path.dirname(PRINTER), name), 'w').close()

    log('Done: UFSD, HTTPD, mvsMF and FTPD installed and set to autostart; RAKF from the base image.')


if __name__ == '__main__':
    main()
