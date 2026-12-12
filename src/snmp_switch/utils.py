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


class PoeConfigError(Exception):
    """The service is not (fully) configured for PoE control. The message names the variable, never its value.
    (Defined here because switches.py imports this module, not the other way round.)"""


# the snmpget.py names of the protocols (-a, -x), mapped to pysnmp's constants; a name pysnmp has no constant for is
# not here, and is refused rather than turned into None
AUTH_PROTOCOLS = {
    'NoAuth': v3arch.asyncio.USM_AUTH_NONE,
    'MD5':    v3arch.asyncio.USM_AUTH_HMAC96_MD5,
    'SHA':    v3arch.asyncio.USM_AUTH_HMAC96_SHA,
    'SHA224': v3arch.asyncio.USM_AUTH_HMAC128_SHA224,
    'SHA256': v3arch.asyncio.USM_AUTH_HMAC192_SHA256,
    'SHA384': v3arch.asyncio.USM_AUTH_HMAC256_SHA384,
    'SHA512': v3arch.asyncio.USM_AUTH_HMAC384_SHA512,
}
PRIV_PROTOCOLS = {
    'NoPriv':     v3arch.asyncio.USM_PRIV_NONE,
    '3DES':       v3arch.asyncio.USM_PRIV_CBC168_3DES,
    'AES':        v3arch.asyncio.USM_PRIV_CFB128_AES,  # net-snmp's plain AES is AES-128
    'AES128':     v3arch.asyncio.USM_PRIV_CFB128_AES,
    'AES192':     v3arch.asyncio.USM_PRIV_CFB192_AES,
    'AES192BLMT': v3arch.asyncio.USM_PRIV_CFB192_AES_BLUMENTHAL,
    'AES256':     v3arch.asyncio.USM_PRIV_CFB256_AES,
    'AES256BLMT': v3arch.asyncio.USM_PRIV_CFB256_AES_BLUMENTHAL,
    'DES':        v3arch.asyncio.USM_PRIV_CBC56_DES,
}


def _required(name):
    value = os.environ.get(name)
    if not value:
        raise PoeConfigError(f'{name} is not set')
    return value


def _protocol(name, table):
    chosen = _required(name)
    if chosen not in table:
        raise PoeConfigError(f'{name} is not one of: {", ".join(table)}')
    return table[chosen], chosen


def mk_params():
    """The parameters of snmp_get_state() and snmp_set_state() (all but the port) from the SNMP_SWITCH_* environment
    variables, which the ansible inventory sets from the switch's config page. PoeConfigError, naming the variable
    (never its value), when one is missing or names a protocol there is no constant for. The keys are only required
    by a protocol that uses them."""
    params = {
        'host': _required('SNMP_SWITCH_HOST'),
        'username': _required('SNMP_SWITCH_USERNAME'),
        'oid': _required('SNMP_SWITCH_OID'),
    }
    params['authProtocol'], auth = _protocol('SNMP_SWITCH_AUTH_PROTOCOL', AUTH_PROTOCOLS)
    params['authKey'] = os.environ.get('SNMP_SWITCH_AUTHKEY') if auth == 'NoAuth' else _required('SNMP_SWITCH_AUTHKEY')
    params['privProtocol'], priv = _protocol('SNMP_SWITCH_PRIV_PROTOCOL', PRIV_PROTOCOLS)
    params['privKey'] = os.environ.get('SNMP_SWITCH_PRIVKEY') if priv == 'NoPriv' else _required('SNMP_SWITCH_PRIVKEY')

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
    pprint({k: '***' if k in ('authKey', 'privKey') and v else v for k, v in params.items()})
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
    except (SnmpError, PoeConfigError) as e:
        print(f'error: {e}', file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':
    sys.exit(main())
