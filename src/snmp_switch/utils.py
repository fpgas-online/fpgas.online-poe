import argparse
import asyncio
import os
import sys
from pprint import pprint

from pysnmp.hlapi import v3arch
from pysnmp.proto import rfc1902
from pysnmp.smi.rfc1902 import ObjectIdentity, ObjectType


class SnmpError(Exception):
    """The switch did not answer, refused the request, or answered with a value that is neither on nor off. The
    message says why, and may name the switch's address: it is for the log, not for a visitor."""


STATES = {1: 'on', 2: 'off'}


def read_state(what, errorIndication, errorStatus, errorIndex, varBinds):
    """'on' or 'off' from the answer of a get or a set, or SnmpError saying why there is none."""
    if errorIndication:
        raise SnmpError(f'{what}: {errorIndication}')
    if errorStatus:
        raise SnmpError(f'{what}: the switch answered {errorStatus} at index {errorIndex}')
    try:
        return STATES[varBinds[0][1]]
    except (IndexError, KeyError, TypeError) as e:
        raise SnmpError(f'{what}: the answer {varBinds!r} is neither on nor off') from e


def mk_params():
    # construct params: a dictionary of parameters
    # everything except the switch port number

    # the keys are the parameter names used by
    # snmp_get_state(), snmp_set_state(),
    # which follows hlapi.UsmUserData, etc.

    # The source of truth is the swich config page,
    # copied to strings in ansible inventory.
    # the protocol deails get mapped to pysnmp.hlapi constants
    # and what physical ports are used.

    # put all the snmp parameters in params dict and return it
    params = {}

    # get local switch settings and secrets from env vars
    for k in (
        'host',
        'username',
        'authKey',
        'privKey',
        'oid',
        ):
            ev_name = f'SNMP_SWITCH_{k.upper()}'
            ev_val = os.environ.get(ev_name)
            # print(f"{ev_name=} {ev_val=}")
            params[k] = ev_val

    # these protocol deails get mapped to pysnmp.hlapi constants:
    # authProtocol, privProtocol

    """
    ansible inventory will use the strings used by snmpget.py:
    -a AUTH-PROTOCOL      authentication protocol ID (MD5|SHA|SHA224|SHA256|SHA384|SHA512)

    map those cli strings to pysnmp.hlapi constants:
    """

    k = os.environ.get('SNMP_SWITCH_AUTH_PROTOCOL')
    params['authProtocol'] = {
        'NoAuth': v3arch.asyncio.USM_AUTH_NONE,
        'MD5':    v3arch.asyncio.USM_AUTH_HMAC96_MD5,
        'SHA':    v3arch.asyncio.USM_AUTH_HMAC96_MD5,
        'SHA224': v3arch.asyncio.USM_AUTH_HMAC128_SHA224,
        'SHA256': v3arch.asyncio.USM_AUTH_HMAC192_SHA256,
        'SHA384': v3arch.asyncio.USM_AUTH_HMAC256_SHA384,
        'SHA512': v3arch.asyncio.USM_AUTH_HMAC384_SHA512,
        }[k]

    """
    same for
   -x PRIV-PROTOCOL      privacy protocol ID (3DES|AES|AES128|AES192|AES192BLMT|AES256|AES256BLMT|DES)
    """

    k = os.environ.get('SNMP_SWITCH_PRIV_PROTOCOL')
    params['privProtocol'] = {
        'NoPriv':     v3arch.asyncio.USM_AUTH_HMAC384_SHA512,
        '3DES':       v3arch.asyncio.USM_PRIV_CBC168_3DES,
        'AES':        None,
        'AES128':     v3arch.asyncio.USM_PRIV_CFB128_AES,
        'AES192':     v3arch.asyncio.USM_PRIV_CFB192_AES,
        'AES192BLMT': None,
        'AES256':     v3arch.asyncio.USM_PRIV_CFB256_AES,
        'AES256BLMT': None,
        'DES':        v3arch.asyncio.USM_PRIV_CBC56_DES,
        }[k]

    # port is the rj45 port on the 24 or 48 or howmanyever port switch.
    # not tcp/udp port.  (which seems to be udp 161)
    # it is set here just to document it.
    params['port'] = None

    return params

async def snmp_get_state(host, username, authKey, privKey, oid, port,
        authProtocol, privProtocol):

    connectto = await v3arch.asyncio.UdpTransportTarget.create((host, 161))
    obj_id = ObjectIdentity(oid + '.' + port)
    obj_get = ObjectType(obj_id)

    auth = v3arch.asyncio.UsmUserData(
        userName=username,
        authKey=authKey,
        authProtocol=authProtocol,
        privKey=privKey,
        privProtocol=privProtocol
    )

    engine = v3arch.asyncio.SnmpEngine()

    iterator = await v3arch.asyncio.get_cmd(
        engine,
        auth,
        connectto,
        v3arch.asyncio.ContextData(),
        obj_get
    )

    errorIndication, errorStatus, errorIndex, varBinds = iterator

    return {
        'errorIndication': errorIndication,
        'errorStatus': errorStatus,
        'errorIndex': errorIndex,
        'varBinds': varBinds,
        'state': read_state(f'get port {port}', *iterator),
    }



async def snmp_set_state(host, username, authKey, privKey, oid, port, state,
        authProtocol, privProtocol):

    """
    state:
        1=on
        2=off
    """

    connectto = await v3arch.asyncio.UdpTransportTarget.create((host, 161))
    obj_id = ObjectIdentity(oid + '.' + port)

    obj_state = ObjectType(obj_id, rfc1902.Integer(state))

    auth = v3arch.UsmUserData(
        userName=username,
        authKey=authKey,
        authProtocol=authProtocol,
        privKey=privKey,
        privProtocol=privProtocol,
    )

    engine = v3arch.SnmpEngine()

    iterator = await v3arch.set_cmd(
        engine,
        auth,
        connectto,
        v3arch.ContextData(),
        obj_state
    )
    errorIndication, errorStatus, errorIndex, varBinds = iterator

    return {
            'errorIndication': errorIndication,
            'errorStatus': errorStatus,
            'errorIndex': errorIndex,
            'varBinds': varBinds,
            'state': read_state(f'set port {port}', *iterator),
    }



def get_args():

    parser = argparse.ArgumentParser(
            description="PoE get and set")

    parser.add_argument('port',
            help='Which physical port on the switch.',
            nargs='?',
            )

    parser.add_argument('state',
            help='1=on, 2=off',
            nargs='?',
            )

    parser.add_argument('-t', '--test', help="run test(s)", action="store_true")
    parser.add_argument('-v', '--verbose', action="store_true")

    args = parser.parse_args()

    return args


def test_mkparams(args):
    params = mk_params()
    params['port'] = args.port
    pprint(params)
    # o = asyncio.get_event_loop().run_until_complete(snmp_get_state( **params ))
    # o = asyncio.run( snmp_get_state(**params) )
    # pprint(o)

def test(args):
    test_mkparams(args)

def main2(args):

    params = mk_params()
    params['port'] = args.port

    o=asyncio.run( snmp_get_state(**params) )
    if args.verbose:
        pprint(o)
    print(f"{args.port=} state={o['state']!r}")

    if args.state is not None:
        o=asyncio.run( snmp_set_state(**params, state=args.state) )
        if args.verbose:
            pprint(o)
        print(f"{args.port=} state={o['state']!r}")


def main():
    """Exit status for the command line: 0, or 1 with the reason on stderr when the switch said no."""
    args = get_args()

    try:
        if args.test:
            test(args)
        else:
            main2(args)
    except SnmpError as e:
        print(f'error: {e}', file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':
    sys.exit(main())
