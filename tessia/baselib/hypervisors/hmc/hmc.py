# Copyright 2016, 2017, 2019 IBM Corp.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Implementation of hypervisor interface for HMC
"""

#
# IMPORTS
#
from copy import deepcopy
from requests.packages import urllib3  # pylint: disable=import-error
from tessia.baselib.common.logger import get_logger
from tessia.baselib.guests.linux.linux import GuestLinux
from tessia.baselib.hypervisors.base import HypervisorBase
from tessia.baselib.hypervisors.hmc.messages import Messages
from tessia.baselib.hypervisors.hmc.volume_descriptor import \
    describe_storage_volume
from tessia.baselib.common.ssh.client import SshClient
from tessia.baselib.common.params_validators.utils import validate_params,\
    validate_params_named
from urllib.parse import urlsplit

import re
import time
import zhmcclient

#
# CONSTANTS AND DEFINITIONS
#

# timeout in seconds to wait for an LPAR activation; zhmcclient's default of
# 60s is too short on some CPCs
LPAR_ACTIVATION_TIMEOUT = 120  # seconds
# regex to wait for in operating system messages
MESSAGES_DEFAULT_PATTERN = r'debirf-rescue:~#\s*$'
# how long to load messages after live image is booted into installer
MSG_POST_LOAD_DURATION = 90  # seconds
# timeout in seconds for network to be up
NETBOOT_LOAD_TIMEOUT = 300  # seconds
# timeout in seconds before the partition is operating
OS_MESSAGES_TIMEOUT = 600  # seconds
# list of manageable DPM partition statuses
VALID_DPM_STATUSES = ('active', 'degraded', 'paused', 'terminated', 'stopped')
# command used to download kernel and initrd
WGET_CMD = "wget --no-check-certificate -nv -O '{tgt}' '{src}'"
# Waiting time to check whether kexec command has failed
KEXEC_WAIT_TIME = 10 # seconds
# Pattern to be checked
KEXEC_ERROR_PATTERN = "Cannot read"

#
# CODE
#


class HypervisorHmc(HypervisorBase):
    """
    This class implements the driver to support the HMC hypervisor type
    """

    # the identifier for this hypervisor class
    HYP_ID = 'hmc'

    @validate_params
    def __init__(self, system_name, host_name, user, passwd, parameters):
        """
        Constructor, store instance values via base class and initialize logger

        Args:
            system_name (str): the name of the CPC hosting the target LPAR
            host_name (str): hostname or ip address of system
            user (str): user to login to HMC
            passwd (str): password to login to HMC
            parameters (dict): values specific to each hypervisor type

        Raises:
            None
        """
        # base class will store instances values
        super().__init__(
            # CPC names are always uppercased
            system_name.upper(),
            host_name,
            user,
            passwd,
            parameters
        )

        self._private_key = None

        if  parameters and "private-key" in parameters:
            self._private_key = parameters["private-key"]
            parameters.pop("private-key")


        # HMC session and client objects to be initialized by login()
        self._conn = None
        # suppress warnings from urllib3 related to cert validation
        urllib3.disable_warnings(
            category=urllib3.exceptions.InsecureRequestWarning)

        # initialize logger object
        self._logger = get_logger(__name__)

        self._logger.debug(
            "create HypervisorHMC: name='%s' host_name='%s' user='%s' "
            "parameters='%s'",
            self.name,
            self.host_name,
            self.user,
            str(self.parameters)
        )
    # __init__()

    def _assert_dpm_status(self, status):
        """
        Validate that the DPM partition is in a manageable status
        """
        if status not in VALID_DPM_STATUSES:
            raise RuntimeError(
                "Partition cannot be managed because its current status "
                "<{}> is invalid, valid statuses are: {}"
                .format(status, ','.join(VALID_DPM_STATUSES)))

        if status == 'degraded':
            self._logger.warning(
                "The current status of the partition is <degraded>")
    # _assert_dpm_status()

    def _compute_cpus(self, cpus_gen, cpus_cp, cpus_ifl, cpc_avail):
        """
        Auxiliary method, determines the number of CPs and IFLs for activation
        based on requested parameters. There are two strategies to handle
        the call:

        Dynamic: no cpu type is defined (cpus_cp and cpus_ifl are zero), in
        this case the function allocates 'cpus_gen' number of CPUs first
        allocating IFLs, then CPs, according to the CPC availability.

        Static: cpu types are defined exactly, in this case the function only
        validates that the CPC resources can fulfill the requested numbers.

        Args:
            cpus_gen (int): requested number of 'generic' cpus (dynamic
                            approach)
            cpus_cp (int): requested number of general purpose cpus
                           (static approach)
            cpus_ifl (int): requested number of IFL cpus (static approach)
            cpc_avail (dict): contains CPC availability of IFLs and CPs

        Returns:
            dict: number of CPs and IFLs to be used for activation

        Raises:
            RuntimeError: in case the available CPUs in the CPC cannot meet
                          the requested CPU numbers
        """
        ret_args = dict()

        # no cpu type specified: use dynamic strategy
        if cpus_cp == 0 and cpus_ifl == 0:
            # total number of cpus exceeds cpc availability: report error
            if cpus_gen > (cpc_avail['cpus_ifl'] + cpc_avail['cpus_cp']):
                raise RuntimeError(
                    'Not enough CPUs available in CPC. Requested: {} CPUs. '
                    'Available: {} CPs, {} IFLs.'.format(
                        cpus_gen, cpc_avail['cpus_cp'], cpc_avail['cpus_ifl']))

            if cpus_gen < cpc_avail['cpus_ifl']:
                ret_args['ifl'] = cpus_gen
                ret_args['cp'] = 0
            else:
                ret_args['ifl'] = cpc_avail['cpus_ifl']
                ret_args['cp'] = cpus_gen - ret_args['ifl']
        # a cpu type was specified: use static strategy
        else:
            if (cpus_cp > cpc_avail['cpus_cp'] or
                    cpus_ifl > cpc_avail['cpus_ifl']):
                raise RuntimeError(
                    'Not enough CPUs available in CPC. Requested: {} CPs, {} '
                    'IFLs. Available: {} CPs, {} IFLs.'.format(
                        cpus_cp, cpus_ifl, cpc_avail['cpus_cp'],
                        cpc_avail['cpus_ifl']))

            ret_args['cp'] = cpus_cp
            ret_args['ifl'] = cpus_ifl
        self._logger.debug("Number of cpus calculated: %s", ret_args)

        return ret_args
    # _compute_cpus()

    def _do_netsetup(self, guest_obj, net_setup, net_boot, notify_boot=None):
        """
        Perform the steps required to bring up the network on the Linux system

        Args:
            guest_obj (Lpar or Partition): zhmcclient object
            net_setup (dict): net_setup parameters
            net_boot (dict): net_boot parameters
            notify_boot (Event): notification object for boot completion

        Raises:
            RuntimeError: timeout
            HTTPError: HMC communication failure
        """
        if not net_setup:
            return

        # password cannot be optional as GuestLinux would fail to connect to a
        # system without password
        os_passwd = net_setup['password']
        # enable network on loaded operating system
        net_cmds = self._prepare_setup_network_cmds(net_setup)

        def _get_guest_os_channel():
            return self._get_os_channel(guest_obj)

        if self._private_key:
            self._get_otp_for_login()

        with Messages.connect(_get_guest_os_channel, self.host_name,
                              self.user, self.passwd) as receiver:
            self._logger.debug("Waiting for live image login prompt")
            self._send_commands(
                guest_obj,
                [('debirf-rescue login:', 'root'), ('Password:', os_passwd)],
                receiver)

            self._logger.debug("Setting up network on live image")
            self._send_commands(guest_obj, net_cmds, receiver)

            if net_boot:
                self._logger.debug("Performing netboot")
                self._execute_kexec(guest_obj, receiver,
                                    net_setup, net_boot)

                kexec_stime = time.monotonic()
                # wait a little to collect reboot logs and
                # check whether kexec is successful
                timeout = time.monotonic() + MSG_POST_LOAD_DURATION
                while timeout - time.monotonic() > 0:
                    for msg in receiver.get_messages(
                            timeout=max(1.0, min(MSG_POST_LOAD_DURATION,
                                                 timeout-time.monotonic()))):
                        self._logger.debug("%s: %s", msg['type'], msg['text'])
                        if time.monotonic() - kexec_stime <= KEXEC_WAIT_TIME :
                            if re.search(KEXEC_ERROR_PATTERN, msg['text']):
                                raise RuntimeError(
                                    "Cannot read /tmp/kernel or /tmp/initrd")
                        # check if we have a notification event in parameters
                        elif notify_boot and not notify_boot.is_set() :
                            self._logger.debug("Notify initial boot complete")
                            notify_boot.set()

        self._logger.debug("Live image stage finished")
    # _do_netsetup()

    def _execute_kexec(self, guest_obj, receiver, net_setup, net_boot):
        """
        Auxiliary method. Execute kexec command on target host.
        This method is only used for the network boot method.

        Args:
            guest_obj (Lpar or Partition): zhmcclient object
            receiver (Messages): messages interface
            net_setup (dict): net_setup parameters
            net_boot (dict): net_boot parameters

        Raises:
            RuntimeError: cannot upload a file via linux session
        """

        kernel_url = net_boot['kernel_url']
        initrd_url = net_boot.get('initrd_url')
        cmdline = net_boot.get('cmdline')

        # send an empty string first to get a matching pattern in send_commands
        kexec_cmds = [('', '#')]

        for source, target in [(kernel_url, '/tmp/kernel'),
                               (initrd_url, '/tmp/initrd')]:
            if source and urlsplit(source).scheme not in (
                    'http', 'https', 'ftp'):
                # connect with an SSH client and transfer files
                self._logger.debug("Transferring %s with SSH client", source)
                linux_obj = GuestLinux(
                    guest_obj.name, net_setup['ip'],
                    'root', net_setup['password'], {})
                try:
                    linux_obj.login()
                    linux_obj.push_file(source, target)
                    linux_obj.logoff()
                except Exception as exc:
                    raise RuntimeError(
                        "Failed to upload {}".format(source)) from exc
            elif source:
                kexec_cmds.append(WGET_CMD.format(src=source, tgt=target))

        kexec_cmd = 'kexec /tmp/kernel'
        if initrd_url:
            kexec_cmd += ' --initrd=/tmp/initrd'
        if cmdline:
            kexec_cmd += " --command-line='{}'".format(cmdline)

        kexec_cmds.append(kexec_cmd)

        self._logger.debug(
            "Executing kexec: kernel_url='%s' initrd_url='%s' cmd='%s'",
            kernel_url, initrd_url, kexec_cmd
        )
        self._send_commands(guest_obj, kexec_cmds, receiver)

        time.sleep(1)
    # _execute_kexec()

    def _get_cpc(self, cpc_name):
        """
        Return the CPC object which corresponds to the name provided.
        """
        try:
            cpc = self._conn[0].cpcs.find(name=cpc_name)
        except zhmcclient.NotFound:
            raise ValueError(
                'CPC <{}> does not exist or is not accessible by this HMC user'
                .format(self.name)) from None
        return cpc
    # _get_cpc()

    def _get_dpm_boot_props(self, guest_obj, boot_params):
        """
        Get boot properties for update on DPM guest from boot_params

        Args:
            guest_obj (Lpar or Partition): zhmcclient object
            boot_params (dict): options as specified in json schema

        Raises:
            NotImplementedError: if cpc in dpm mode has no storage management
                                 firmware feature

        Returns:
            dict: parameters to update on DPM guest
        """
        if boot_params['boot_method'] in ('dasd', 'scsi'):
            # make sure storage management is available
            try:
                guest_obj.feature_enabled('dpm-storage-management')
            except ValueError:
                raise NotImplementedError(
                    'Load operation on DPM enabled CPCs without storage '
                    'management firmware feature is not supported')

            svol_uri = self._get_svol_uri(guest_obj, boot_params)
            # update_boot_params
            return {
                'boot-device': 'storage-volume',
                'boot-storage-volume': svol_uri,
            }
        # network boot
        if boot_params['boot_method'] in ('ftp', 'ftps', 'sftp'):
            # update_boot_params
            parsed_url = urlsplit('{boot_method}://{insfile}'.format(
                **boot_params))
            return {
                'boot-device': boot_params['boot_method'],
                'boot-ftp-host': parsed_url.hostname,
                'boot-ftp-username': parsed_url.username or 'anonymous',
                'boot-ftp-password': parsed_url.password or 'anonymous',
                'boot-ftp-insfile': parsed_url.path,
            }

        return {}
    # _get_dpm_boot_props()

    def _get_guest(self, cpc_obj, guest_name):
        """
        Return the Partition (if on DPM) or Lpar (non DPM) object which
        corresponds to the name provided.
        """
        if cpc_obj.dpm_enabled:
            try:
                guest_obj = cpc_obj.partitions.find(name=guest_name.lower())
            except zhmcclient.NotFound:
                raise ValueError(
                    'Partition <{}> does not exist or is not accessible by '
                    'this HMC user'.format(guest_name.lower())) from None
            self._assert_dpm_status(guest_obj.get_property('status'))
        else:
            try:
                guest_obj = cpc_obj.lpars.find(name=guest_name.upper())
            except zhmcclient.NotFound:
                raise ValueError(
                    'LPAR <{}> does not exist or is not accessible by '
                    'this HMC user'.format(guest_name.upper())) from None
        return guest_obj
    # _get_guest()

    def _get_os_channel(self, guest_obj):
        """
        Retrieve OS channel topic from guest object

        Args:
            guest_obj (Union[LPAR, Partition]): LPAR or DPM Partition

        Returns:
            str: os messages channel name (STOMP topic)

        Raises:
            RuntimeError: OS messages channel could not be found
            zhmcclient.HTTPError: other HMC errors
        """
        self._logger.debug("Opening OS messages channel ")
        timeout = time.monotonic() + MSG_POST_LOAD_DURATION
        while timeout - time.monotonic() > 0:
            try:
                return guest_obj.open_os_message_channel(
                    include_refresh_messages=True)
            except zhmcclient.HTTPError as exc:
                if exc.http_status == 409 and exc.reason == 332:
                    # The messages interface for the partition
                    # is not available, try again once more
                    time.sleep(2)
                elif exc.http_status == 409 and exc.reason == 331:
                    # Topic already exists for this partition
                    # for the current API session
                    # Which means, we need to get the list of existing topics
                    # and pick one from there
                    all_topics = self._conn[0].session.get_notification_topics(
                    )
                    # From all the topics returned we only need those that are
                    # related to os-message-notification AND have the desired
                    # LPAR object specified
                    # LPAR object has its unique ID, and we search for it
                    # in the 'object-uri' field (comparing this directly is
                    # not robust enough)
                    os_topics = [
                        topic['topic-name'] for topic in all_topics if (
                            topic['topic-type'] == 'os-message-notification'
                            and topic['object-uri'].split(
                                '/')[-1] == guest_obj.uri.split('/')[-1]
                        )]
                    if not os_topics:
                        # none found - that is very much an error
                        self._logger.debug(
                            'No matching topic found for LPAR object %s: %s',
                            guest_obj.uri, all_topics)
                        raise RuntimeError(
                            'Could not determine OS messages topic') from None

                    if len(os_topics) > 1:
                        # make a note, but can probably work
                        self._logger.debug(
                            'Multiple topics found for LPAR object %s: %s',
                            guest_obj.uri, all_topics)

                    return os_topics[0]
                else:
                    raise

        raise RuntimeError("Timed out waiting for OS messages channel")

    def _get_otp_for_login(self):
        """
        SSH to the HMC using the private key
        Fetches the OTP for Login and set it as password in HMC object.
        """
        user = "hmcmanager"

        ssh_conn = SshClient()
        ssh_conn.login(
            host_name = self.host_name,
            user = user,
            passwd = None,
            private_key_str = self._private_key,
            timeout=60
        )

        shell_obj = ssh_conn.open_shell()

        _, output = shell_obj.run("w3idtool getpw")

        hmc_password = output.split()[-1]
        self.passwd = hmc_password

    def _get_svol_uri(self, part_obj, boot_params):
        """
        Find the uri of a storage volume
        """
        if boot_params['boot_method'] == 'scsi':
            sg_type = 'fcp'
            prop_key = 'uuid'
            prop_value = boot_params['uuid']
        else:
            sg_type = 'fc'
            prop_key = 'device-number'
            prop_value = boot_params['devicenr']

        self._logger.debug("Looking for storage volume object with %s='%s'",
                           prop_key, prop_value)
        # search the corresponding volume in the storage groups attached to the
        # partition
        for sg_uri in part_obj.get_property('storage-group-uris'):
            sg_obj = (part_obj.manager.cpc.manager.console.storage_groups
                      .resource_object(sg_uri))
            if sg_obj.get_property('type').lower() != sg_type:
                self._logger.debug(
                    "Skipping storage group %s, type '%s' (actual) != '%s' "
                    "(expected)", sg_obj.get_property('name'),
                    sg_obj.get_property('type').lower(), sg_type)
                continue
            # find the matching volume
            for sg_vol in sg_obj.storage_volumes.list():
                sg_vol.pull_full_properties()
                try:
                    sg_vol_value = sg_vol.properties[prop_key]
                except KeyError:
                    continue
                if sg_vol_value.lower() != prop_value.lower():
                    continue
                if sg_vol.properties['usage'] != 'boot':
                    sg_vol.update_properties({'usage': 'boot'})
                return sg_vol.get_property('element-uri')

        raise ValueError(
            'Storage volume <{}:{}> not found or not attached to partition'
            .format(prop_key, prop_value))
    # _get_svol_uri()

    def _load(self, guest_obj, boot_params):
        """
        Perform the load operation on a profile according to the specified
        method.

        Args:
            guest_obj (Lpar or Partition): zhmcclient object
            boot_params (dict): options as specified in json schema

        Raises:
            NotImplementedError: if cpc in dpm mode has no storage management
                                 firmware feature
            ValueError: if an unsupported boot method is specified
        """
        if boot_params['boot_method'] == 'none':
            self._logger.debug("No boot should be performed")
            return

        self._logger.debug("Performing boot")

        # dpm mode
        if isinstance(guest_obj, zhmcclient.Partition):
            # perform load of a storage volume
            update_props = self._get_dpm_boot_props(guest_obj, boot_params)
            if not update_props:
                self._logger.warning("Unsupported boot parameters, "
                                     "no boot performed")
                return

            if guest_obj.get_property('status') != 'stopped':
                self._logger.debug("Stopping partition")
                guest_obj.stop(wait_for_completion=True)
                guest_obj.wait_for_status('stopped')
            guest_obj.update_properties(update_props)
            self._logger.debug("Starting partition")
            guest_obj.start(wait_for_completion=True)
            return

        # perform load of a SCSI disk
        if boot_params['boot_method'] == 'scsi':
            guest_obj.scsi_load(
                load_address=self._normalize_address(boot_params['devicenr']),
                wwpn=boot_params['wwpn'],
                lun=boot_params['lun'],
                wait_for_completion=True,
                force=True
            )
        # perform load of a DASD disk
        elif boot_params['boot_method'] == 'dasd':
            guest_obj.load(
                load_address=self._normalize_address(boot_params['devicenr']),
                wait_for_completion=True,
                force=True)

        # perform load of a NVME disk
        elif boot_params['boot_method'] == 'nvme':
            body=dict()
            body['load-parameter']=''
            body['secure-boot']=False
            body['clear-indicator']=True
            body['disk-partition-id']=0
            body['force']=True

            uri = guest_obj.uri + '/operations/nvme-load'

            body['load-address'] = boot_params['devicenr']
            self._conn[1].post(uri=uri,
                 body=body,
                 wait_for_completion=True,
                 operation_timeout=None)

        # sanity check
        elif boot_params['boot_method'] in ('ftp', 'ftps', 'sftp'):
            raise ValueError('{} boot is only available in DPM mode'.format(
                boot_params['boot_method']))
    # _load()

    @staticmethod
    def _normalize_address(address):
        """
        Convert the load address to the format expected by the HMC API.

        Args:
            address (str): string in the format 0.0.1500 or 1500

        Returns:
            str: normalized load address
        """
        return address.replace('.', '')[-5:]
    # _normalize_address()

    def _prepare_setup_network_cmds(self, net_setup):
        """
        Auxiliary method. Setup the network on the loaded operating system.

        Args:
            net_setup (dict): dictionary with network parameters

        Returns:
            List[str]: network setup commands
        """
        self._logger.debug(
            "Setting up network: args='%s'",
            # log arguments without a specific key
            {k: v for k, v in net_setup.items() if k != 'password'}
        )

        net_cmds = []
        ip_addr = net_setup['ip']
        dns_servers = net_setup.get('dns')
        subnet_mask = net_setup['mask']
        gw_addr = net_setup['gateway']
        vlan_id = net_setup.get('vlan')

        # PCI card: find out interface name
        if net_setup.get('type') == 'pci':
            # export interface name
            net_cmds.extend([
                "DEV_PATH=$(dirname $(grep -m1 -r '0x0*{}' --include "
                "function_id /sys/bus/pci/devices/*))".format(
                    net_setup['device'].lower()),
                "export IFACE_NAME=$(ls -1 ${DEV_PATH}/net | head -1)",
            ])

        # OSA card: define additional options
        else:
            mac_addr = net_setup['mac']
            channel = net_setup['device']
            options = deepcopy(net_setup.get('options', {}))
            try:
                layer2 = options.pop('layer2')
                layer2 = {
                    'true': 1, 'false': 0, '1': 1, '0': 0
                }[str(layer2).lower()]
            # option not specified or unknown value used: defaults to off
            except (KeyError, ValueError):
                layer2 = 0

            if channel.find(',') != -1:
                ch_list = channel.split(',')
            else:
                ch_list = [channel]
                ch_list.append(hex(int(channel, 16)+1).lstrip("0x"))
                ch_list.append(hex(int(channel, 16)+2).lstrip("0x"))

            # build the options string, layer2 should always come first
            str_option = '-o layer2={}'.format(layer2)
            for key, value in options.items():
                str_option += ' -o {}={}'.format(key, value)

            net_cmds.extend([
                # make the osa channels available
                "cio_ignore -r {}".format(','.join(ch_list)),
                # activate the osa card
                "znetconf -a {} {}".format(
                    ch_list[0].replace("0.0.", ""), str_option),
            ])

            # set interface name
            full_ccw = ch_list[0]
            if '.' not in full_ccw:
                full_ccw = '0.0.{}'.format(full_ccw)
            net_cmds.append('export IFACE_NAME=$(ls -1 /sys/devices/qeth/{}/'
                            'net | head -1)'.format(full_ccw))
            # layer2 active: set mac address for network interface
            if layer2 == 1 and mac_addr:
                net_cmds.append(
                    "ip link set $IFACE_NAME address {}".format(mac_addr))

        if vlan_id:
            net_cmds.extend([
                'ip link add link ${{IFACE_NAME}} name ${{IFACE_NAME}}.{vlan} '
                'type vlan id {vlan}'.format(vlan=vlan_id),
                'ip link set $IFACE_NAME up',
                'export IFACE_NAME=${{IFACE_NAME}}.{}'.format(vlan_id)
            ])
        net_cmds.extend([
            # set ip address and network mask
            "ip addr add {}/{} dev $IFACE_NAME".format(ip_addr, subnet_mask),
            "ip link set $IFACE_NAME up",
            # set default gateway
            "ip route add default via {}".format(gw_addr),
        ])
        if dns_servers:
            net_cmds.append("echo > /etc/resolv.conf")
            for dns_entry in dns_servers:
                net_cmds.append(
                    "echo 'nameserver {}' >> /etc/resolv.conf"
                    .format(dns_entry))

        # sometimes the LPAR is unreachable from the network until a ping
        # is performed (likely because of arp cache)
        net_cmds.append("ping -c 1 {}".format(gw_addr))
        return net_cmds
    # _prepare_setup_network_cmds()

    def _send_commands(self, guest_obj, commands, msg_channel):
        """
        Send command list to a system via HMC

        Args:
            guest_obj (Lpar or Partition): zhmcclient object
            commands (List): list of commands to send.
                             Command may be a tuple (pattern, command) to wait
                             for a pattern to appear on msg_channel
            msg_channel (zhmcclient.NotificationReceiver): message channel

        Raises:
            TimeoutError: operation took too long
        """
        if not commands:
            return

        # command generator
        def _get_cmd(commands):
            for cmd in commands:
                if isinstance(cmd, str):
                    yield (MESSAGES_DEFAULT_PATTERN, cmd)
                else:
                    yield cmd

        # the api has a limit of 200 chars per call so we need
        # to split the commands in smaller pieces
        def _string_to_chunks(string, size=200):
            if len(string) < size:
                yield string
                return

            # save command to a temporary file - 'tr' reads stdin as is
            yield "tr -d '\\n' > /tmp/command"
            for start in range(0, len(string), size):
                yield string[start:start+size]

            # stop reading stdin
            yield '^D'
            # run command from temporary file
            yield '. /tmp/command'

        timeout = time.monotonic() + OS_MESSAGES_TIMEOUT
        command_gen = _get_cmd(commands)
        pattern, cmd = next(command_gen)
        try:
            # allow first command to skip waiting for messages
            # by specifying an empty wait pattern
            if not pattern:
                for chunk in _string_to_chunks(cmd):
                    guest_obj.send_os_command(chunk)
                pattern, cmd = next(command_gen)

            while time.monotonic() < timeout:
                # wait for pattern to appear
                messages = msg_channel.get_messages(60.0)
                if not messages:
                    self._logger.debug("Still waiting for '%s' prompt",
                                       pattern)
                    continue

                # log messages
                for msg in messages:
                    self._logger.debug("%s: %s", msg['type'], msg['text'])

                # react to pattern with one command only
                for text in [msg['text'] for msg in messages
                             if msg['type'] == 'OS message']:
                    if re.search(pattern, text):
                        for chunk in _string_to_chunks(cmd):
                            guest_obj.send_os_command(chunk)
                        pattern, cmd = next(command_gen)
                        break

        except StopIteration:
            pass

        if time.monotonic() > timeout:
            raise TimeoutError(
                "Timed out communicating with OS Messages interface")
    # _send_commands()

    def _update_resources_lpar(self, args, guest_obj):
        """
        Auxiliary method. If resources are different, we need to change the
        HMC profile before performing the LOAD, otherwise the amount of memory
        or cpus will not change.

        Args:
            args (dict): values to be applied to profile
            guest_obj (Lpar): zhmclient Lpar object

        Raises:
            zhmcclient.HTTPError: an HMC operation fails
        """
        # profiles have the same name as the LPARs
        image_profile = guest_obj.manager.cpc.image_activation_profiles.find(
            name=guest_obj.properties['name'])
        image_profile.pull_full_properties()
        img_properties = image_profile.properties
        updates = dict()

        # set memory specified by user in profile
        if 'mem' in args and img_properties['central-storage'] != args['mem']:
            updates['central-storage'] = args['mem']

        # honour the requested processor mode; fall back to 'shared' when
        # no explicit mode was requested (preserves original behaviour)
        desired_mode = args.get('cpu_mode', 'shared')
        if desired_mode == 'dedicated':
            cp_key = 'number-dedicated-general-purpose-processors'
            ifl_key = 'number-dedicated-ifl-processors'
        else:
            cp_key = 'number-shared-general-purpose-processors'
            ifl_key = 'number-shared-ifl-processors'

        if 'cp' in args and img_properties.get(cp_key) != args['cp']:
            updates[cp_key] = args['cp']

        if 'ifl' in args and img_properties.get(ifl_key) != args['ifl']:
            updates[ifl_key] = args['ifl']

        if img_properties['processor-usage'] != desired_mode:
            updates['processor-usage'] = desired_mode

        # new config matches profile: nothing to do
        if not updates:
            return

        self._logger.debug("Updating image profile: args='%s'", updates)
        image_profile.update_properties(updates)
        self._logger.debug("Image profile updated")
        # we need to activate the LPAR or re-activate so changes get applied
        self._logger.info("LPAR needs to be reactivated after profile update")

        guest_obj.pull_full_properties()
        if guest_obj.get_property('status') != 'not-activated':
            self._logger.debug("Deactivating LPAR")
            try:
                guest_obj.deactivate(wait_for_completion=True, force=True)
                self._logger.debug("LPAR deactivated")
            except zhmcclient.HTTPError as exc:
                if exc.http_status == 500 and exc.reason == 263:
                    # LPAR is in a deactivated state.
                    self._logger.debug("Already deactivated")
                else:
                    raise

        self._logger.debug("Activating LPAR")
        try:
            guest_obj.activate(activation_profile_name=img_properties['name'],
                               wait_for_completion=False, force=True)
            # wait for LPAR to become active in either state; see
            # HMC Web Services API "Activate Logical Partition"
            # use longer timeout than zhmcclient's default (see constant)
            guest_obj.wait_for_status(['not-operating', 'operating'],
                                      LPAR_ACTIVATION_TIMEOUT)
        except zhmcclient.HTTPError as exc:
            if exc.http_status == 500 and exc.reason == 263:
                # Activation is complete. The load was not processed.
                self._logger.info("LPAR activation is complete")
            else:
                raise
    # _update_resources_lpar()

    def _update_resources_partition(self, args, part_obj):
        """
        Update the partition properties to the resquested memory and cpu values

        Args:
            part_obj (Partition): zhmclient Partition object
            args (dict): values to be applied
        """
        part_obj.pull_full_properties()
        properties = part_obj.properties
        updates = dict()

        if 'mem' in args and properties['maximum-memory'] != args['mem']:
            updates['initial-memory'] = args['mem']
            updates['maximum-memory'] = args['mem']

        if 'cp' in args and properties['cp-processors'] != args['cp']:
            updates['cp-processors'] = args['cp']

        if 'ifl' in args and properties['ifl-processors'] != args['ifl']:
            updates['ifl-processors'] = args['ifl']

        # honour the requested processor mode; fall back to 'shared' when
        # no explicit mode was requested (preserves original behaviour)
        desired_mode = args.get('cpu_mode', 'shared')
        if properties['processor-mode'] != desired_mode:
            updates['processor-mode'] = desired_mode

        # new config matches partition profile: nothing to do
        if not updates:
            return

        self._logger.debug(
            "Updating partition properties: args='%s'", updates
        )
        # do not perform a stop on a stopped partition as this will raise an
        # error
        if part_obj.get_property('status') != 'stopped':
            part_obj.stop(wait_for_completion=True)
            part_obj.wait_for_status('stopped')
            # the object has caching issues which in certain situations cause
            # the status not to be updated, so we explicitly fetch properties
            # again here
            part_obj.pull_full_properties()
        part_obj.update_properties(updates)
    # _update_resources_partition()

    def login(self, timeout=60):
        """
        Execute the login to the HMC using the credentials
        provided.

        Args:
            timeout (int): how long in seconds to wait for connection

        Raises:
            ValueError: invalid credentials
            RuntimeError: other logon failures
        """
        self._logger.debug(
            "performing LOGIN HypervisorHMC: name='%s' host_name='%s' "
            "user='%s' parameters='%s' timeout='%s'",
            self.name,
            self.host_name,
            self.user,
            str(self.parameters),
            timeout,
        )

        if self._conn is not None:
            self._logger.warning(
                "Login called with connection already active:"
                " dropping previous connection object"
            )

        if self._private_key:
            self._get_otp_for_login()

        rt_config = zhmcclient.RetryTimeoutConfig(connect_timeout=timeout)
        session = zhmcclient.Session(
            self.host_name, self.user, self.passwd,
            retry_timeout_config=rt_config,
            port=self.parameters.get('port', zhmcclient.DEFAULT_HMC_PORT),
            verify_cert=False)
        try:
            session.logon()
        except zhmcclient.ServerAuthError as exc:
            if exc.details.http_status == 403:  # forbidden - logon failed
                explanation = 'HMC login failed: ' + {
                    0: 'User authentication failed.'
                       ' Please check if the user exists on HMC and valid'
                       ' credentials are specified in hypervisor profile.',
                    40: 'The user is disabled on HMC. Please reactivate the'
                        ' the user on HMC.',
                    41: 'The user is not authorized to use the'
                        ' HMC Web Services interface. Please check'
                        ' user access rights on HMC.'
                }.get(exc.details.reason, exc.details.message)
                raise ValueError(explanation) from exc
            # raise default
            raise RuntimeError('HMC login failed') from exc

        self._conn = (zhmcclient.Client(session), session)
    # login()

    def logoff(self):
        """
        Close an active connection to the HMC

        Args:
            None

        Raises:
            ConnectionError: if session does not exist yet
        """
        self._logger.debug(
            "performing LOGOFF HypervisorHMC: name='%s' host_name='%s' "
            "user='%s' parameters='%s'",
            self.name,
            self.host_name,
            self.user,
            str(self.parameters)
        )
        if self._conn is None:
            raise ConnectionError("You need to login first.")

        self._conn[1].logoff()
        self._conn = None
    # logoff()

    def query_dpm_storage_devices(self, guest_name):
        """
        Ask HMC the specifics of storage devices defined in a storage group.
        Only valid for CPC in DPM mode.

        Args:
            guest_name (str): guest name

        Returns:
            list[VolumeDescriptor]: information about volumes obtained from HMC
        """

        self._logger.debug(
            "Query storage group: cpc='%s', guest='%s'",
            self.name, guest_name)

        needs_logon = not self._conn
        if needs_logon:
            self.login()

        cpc_obj = self._get_cpc(self.name)
        guest_obj = self._get_guest(cpc_obj, guest_name)
        if not isinstance(guest_obj, zhmcclient.Partition):
            self._logger.debug("No additional storage information available")
            return []

        try:
            storage_groups = guest_obj.list_attached_storage_groups()
        except zhmcclient.Error as exc:
            self._logger.debug("Error retrieving storage data: %s", str(exc))
            return []

        if not storage_groups:
            self._logger.warning("No storage groups found for guest '%s'",
                                 guest_name)
            return []

        attached_volumes = []
        for group in storage_groups:
            self._logger.debug("Requesting volumes for storage group %s",
                               group.uri)
            volumes = group.storage_volumes.list(full_properties=True)
            for volume in volumes:
                attached_volumes.append(
                    describe_storage_volume(volume, guest_obj))

        return attached_volumes

    # query_dpm_storage_devices()

    @validate_params_named(param_name='boot_device')
    def set_boot_device(self, guest_name, boot_device):
        """
        Set boot device for next load

        Args:
            guest_name (str): guest to operate on
            boot_device (dict): boot device config
        """
        self._logger.debug(
            "performing SET_BOOT_DEVICE HypervisorHmc: name='%s', guest='%s' "
            "boot_device='%s'",
            self.name,
            guest_name,
            str(boot_device)
        )
        needs_logon = not self._conn
        if needs_logon:
            self.login()

        cpc_obj = self._get_cpc(self.name)
        if cpc_obj.dpm_enabled:
            self._logger.debug("DPM mode: set boot device")
            guest_obj = self._get_guest(cpc_obj, guest_name)
            update_props = self._get_dpm_boot_props(guest_obj, boot_device)
            guest_obj.update_properties(update_props)
        else:
            self._logger.debug("Non-DPM mode: set boot device is ignored")

        if needs_logon:
            self.logoff()

    @validate_params
    def start(self, guest_name, cpu, memory, parameters, notify=None):
        """
        Activate (If necessary) and IPL a target LPAR

        Args:
            guest_name (str): LPAR/partition name
            cpu (int): number of CPU's to assign
            memory (int): amount of memory to assign in megabytes.
            parameters (dict): contains the CPC name and boot type config
            notify (Event): a notification object

        Raises:
            ConnectionError: if session does not exist yet
            ValueError: if an object (cpc, lpar) cannot be retrieved
            zhmcclient.HTTPError: an HMC operation fails
        """
        self._logger.debug(
            "performing START HypervisorHMC: name='%s' host_name='%s' "
            "user='%s' guest_name='%s' cpu='%s' memory='%s' parameters='%s'",
            self.name,
            self.host_name,
            self.user,
            guest_name,
            cpu,
            memory,
            str(parameters)
        )

        if not self._conn:
            raise ConnectionError("You need to login first")

        cpc_obj = self._get_cpc(self.name)
        # validate load parameters against cpc operation mode
        if parameters['boot_params']['boot_method'] == 'scsi':
            if cpc_obj.dpm_enabled and (
                    'uuid' not in parameters['boot_params']):
                raise ValueError(
                    'For a CPC in DPM mode the scsi volume UUID must be '
                    'provided')
            if not cpc_obj.dpm_enabled and not(
                    parameters['boot_params'].get('lun') and
                    parameters['boot_params'].get('wwpn') and
                    parameters['boot_params'].get('devicenr')):
                raise ValueError('For a CPC in classic mode the scsi DEVNO, '
                                 'WWPN and LUN must be provided')
        # validate cpus input
        if cpu and (parameters.get('cpus_cp') or parameters.get('cpus_ifl')):
            raise ValueError(
                'cpu parameter must be 0 when static configuration (cpus_cp '
                'and/or cpus_ifl) is entered')

        guest_obj = self._get_guest(cpc_obj, guest_name)

        resource_args = {}
        cpus_cp = parameters.get('cpus_cp', 0)
        cpus_ifl = parameters.get('cpus_ifl', 0)

        # cpu specified: compute number of processors
        if cpu or cpus_cp or cpus_ifl:
            resource_args = self._compute_cpus(
                cpu, cpus_cp, cpus_ifl,
                {'cpus_ifl': cpc_obj.properties['processor-count-ifl'],
                 'cpus_cp': (
                     cpc_obj.properties['processor-count-general-purpose'])}
            )
        # propagate cpu_mode so _update_resources_* can apply it
        if parameters.get('cpu_mode'):
            resource_args['cpu_mode'] = parameters['cpu_mode']
        # set storage (0 means do not update the parameter)
        if memory:
            resource_args['mem'] = memory

        # resources specified by user: update guest's properties as needed
        if resource_args:
            if isinstance(guest_obj, zhmcclient.Partition):
                self._update_resources_partition(resource_args, guest_obj)
            else:
                self._update_resources_lpar(resource_args, guest_obj)

        # classic mode: make sure the LPAR is active before performing a load
        guest_obj.pull_full_properties()
        if isinstance(guest_obj, zhmcclient.Lpar) and (
                guest_obj.get_property('status') == 'not-activated'):
            self._logger.info("LPAR is deactivated, activating")
            try:
                guest_obj.activate(
                    activation_profile_name=guest_obj.properties['name'],
                    wait_for_completion=False, force=True)
                # wait for LPAR to become active in either state; see
                # HMC Web Services API "Activate Logical Partition"
                # use longer timeout than zhmcclient's default (see constant)
                guest_obj.wait_for_status(['not-operating', 'operating'],
                                          LPAR_ACTIVATION_TIMEOUT)
            except zhmcclient.HTTPError as exc:
                if exc.http_status == 500 and exc.reason == 263:
                    # Activation is complete. The load was not processed.
                    self._logger.info("LPAR activation is complete")
                else:
                    raise

        self._load(guest_obj, parameters['boot_params'])

        # no network setup requested: nothing to do
        if 'netsetup' in parameters['boot_params']:
            self._do_netsetup(
                guest_obj,
                parameters['boot_params'].get('netsetup'),
                parameters['boot_params'].get('netboot'),
                notify)
    # start()

    @validate_params
    def stop(self, guest_name, parameters):
        """
        Deactivate a target LPAR

        Args:
            guest_name (str): target LPAR name.
            parameters (dict): content specific to each hypervisor type.
                               In this case not used.

        Raises:
            ConnectionError: if session is not created yet
        """
        if self._conn is None:
            raise ConnectionError("You need to login first")

        self._logger.debug(
            "performing STOP HypervisorHMC: name='%s' host_name='%s' "
            "user='%s' guest_name=%s parameters='%s'",
            self.name,
            self.host_name,
            self.user,
            guest_name,
            str(parameters)
        )
        cpc_obj = self._get_cpc(self.name)
        guest_obj = self._get_guest(cpc_obj, guest_name)

        if isinstance(guest_obj, zhmcclient.Partition):
            # partition already stopped: nothing to do
            if guest_obj.get_property('status') == 'stopped':
                return
            guest_obj.stop(wait_for_completion=True)
        else:
            guest_obj.deactivate(wait_for_completion=True, force=True)
    # stop()

    def reboot(self, guest_name, parameters):
        """
        Reboot a target LPAR

        Args:
            guest_name (str): target LPAR name.
            parameters (dict): content specific to each hypervisor type.
            In this case, the CPC name.

        Raises:
            ConnectionError: if session is not created yet
            zhmcclient.HTTPError: an HMC operation fails
        """
        if self._conn is None:
            raise ConnectionError("You need to login first")

        self._logger.debug(
            "performing REBOOT HypervisorHMC: name='%s' host_name='%s' "
            "user='%s' guest_name=%s parameters='%s'",
            self.name,
            self.host_name,
            self.user,
            guest_name,
            str(parameters)
        )
        cpc_obj = self._get_cpc(self.name)
        guest_obj = self._get_guest(cpc_obj, guest_name)

        # dpm mode: simply stop and start
        if isinstance(guest_obj, zhmcclient.Partition):
            if guest_obj.get_property('status') != 'stopped':
                guest_obj.stop(wait_for_completion=True)
                guest_obj.wait_for_status('stopped')
            guest_obj.start(wait_for_completion=True)
            return

        # classic mode: need to retireve last used load address and load type,
        # then deactivate/activate/load
        guest_obj.pull_full_properties()
        img_profile = guest_obj.properties['next-activation-profile-name']
        # lun set: use scsi load
        if guest_obj.properties['last-used-logical-unit-number'] != '0':
            load_method = guest_obj.scsi_load
            load_kwargs = {
                'load_address': guest_obj.properties['last-used-load-address'],
                'wwpn': guest_obj.properties['last-used-world-wide-port-name'],
                'lun': guest_obj.properties['last-used-logical-unit-number'],
                'wait_for_completion': True,
                'force': True,
            }
        # normal load
        else:
            load_method = guest_obj.load
            load_kwargs = {
                'load_address': guest_obj.properties['last-used-load-address'],
                'wait_for_completion': True,
                'force': True,
            }

        if guest_obj.get_property('status') != 'not-activated':
            self._logger.info("Deactivating LPAR")
            try:
                guest_obj.deactivate(wait_for_completion=True, force=True)
                self._logger.debug("LPAR deactivated")
            except zhmcclient.HTTPError as exc:
                if exc.http_status == 500 and exc.reason == 263:
                    # LPAR is in a deactivated state.
                    self._logger.debug("Already deactivated")
                else:
                    raise

        self._logger.info("Activating LPAR")
        try:
            guest_obj.activate(
                activation_profile_name=img_profile,
                wait_for_completion=False, force=True)
            # wait for LPAR to become active in either state; see
            # HMC Web Services API "Activate Logical Partition"
            # use longer timeout than zhmcclient's default (see constant)
            guest_obj.wait_for_status(['not-operating', 'operating'],
                                      LPAR_ACTIVATION_TIMEOUT)
        except zhmcclient.HTTPError as exc:
            if exc.http_status == 500 and exc.reason == 263:
                # Activation is complete. The load was not processed.
                self._logger.info("LPAR activation is complete")
            else:
                raise

        load_method(**load_kwargs)
    # reboot()
# HypervisorHmc
