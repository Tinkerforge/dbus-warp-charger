#!/usr/bin/env python
# https://docs.warp-charger.com/en/docs/interfaces/mqtt_http/api_reference/evse

# import normal packages
import platform
import logging
import sys
import os
if sys.version_info.major == 2:
    import gobject
else:
    from gi.repository import GLib as gobject
import time
import math
import requests # for http GET
import configparser # for config/ini file

# our own packages from victron
sys.path.insert(1, os.path.join(os.path.dirname(__file__), '/opt/victronenergy/dbus-systemcalc-py/ext/velib_python'))
from vedbus import VeDbusService
from vedbus import VeDbusItemImport
import dbus
import dbuswarpev

# https://github.com/Tinkerforge/esp32-firmware/blob/master/software/src/modules/meters/meter_value_id.csv
VoltageLNAvg = 7
CurrentLSumImExSum = 33
PowerActiveL1ImExDiff = 39
PowerActiveL2ImExDiff = 48
PowerActiveL3ImExDiff = 57
PowerActiveLSumImExDiff = 74
EnergyActiveLSumImport = 209
EnergyActiveLSumImExSum = 213
FrequencyLAvg = 364

index_map = [
    ('/Ac/L1/Power', PowerActiveL1ImExDiff),
    ('/Ac/L2/Power', PowerActiveL2ImExDiff),
    ('/Ac/L3/Power', PowerActiveL3ImExDiff),
    ('/Ac/Power', PowerActiveLSumImExDiff),
    ('/Ac/Voltage', VoltageLNAvg),
    ('/Ac/Frequency', FrequencyLAvg),
    ('/Current', CurrentLSumImExSum)
]

slot_map = [
    (0, "Supply cable"),
    (1, "Typ-2 charging cable"),
    (2, "Shutdown input"),
    (3, "Configurable input"),
    (4, "Manual charge release"),
    (5, "Configuration"),
    (6, "User/NFC"),
    (7, "Charge Manager"),
    (8, "External Control"),
    (9, "Modbus TCP current"),
    (10, "Modbus TCP clearance"),
    (11, "OCPP"),
    (12, "Energy/Time limit"),
    (13, "Meter monitoring"),
    (14, "Automation"),
    (15, "EEBUS"),
    (16, "§14a EnWG"),
    (17, "OVE R 37"),
]

"""
Wallbox settings:

PV Excess needs to be activated and configured to use "auto" mode (PV Excess)
External control also needs to be activated
"""

class SystemBus(dbus.bus.BusConnection):
    def __new__(cls):
        return dbus.bus.BusConnection.__new__(cls, dbus.bus.BusConnection.TYPE_SYSTEM)

class SessionBus(dbus.bus.BusConnection):
    def __new__(cls):
        return dbus.bus.BusConnection.__new__(cls, dbus.bus.BusConnection.TYPE_SESSION)

def get_bus() -> dbus.bus.BusConnection:
    return SessionBus() if "DBUS_SESSION_BUS_ADDRESS" in os.environ else SystemBus()

class DbusWARPChargerService:
    def __init__(self, servicename, paths, productname='warp-charger', connection='WARP-Charger HTTP API service', logger=logging.getLogger(__name__)):
        self.enableEVSupport=False
        self.enable_charging = True # start/stop
        self._valuesUpdated=False
        self._valuesUpdatedEV=False
        self._config=None
        self._type=None
        self._serial=None
        self._evConnected=False
        self.logger=logger
        self._workPath = os.path.dirname(os.path.realpath(__file__))
        self._configFileDefault=("%s/config.default.ini" % (self._workPath))
        self._configFileLocal=("%s/config.ini" % (self._workPath))

        config = self._getConfig()
        deviceinstance = int(self._getConfigValue('Deviceinstance'))
        self.ip = str(self._getConfigValue('IP'))
        self.acposition = int(self._getConfigValue('Position'))

        # Protocol / TLS handling.
        # Newer WARP firmware can be set to "secure (HTTPS) only", in which case
        # plain HTTP requests get a non-JSON "HTTP disabled; use HTTPS instead"
        # reply and the driver crashes. Make the scheme configurable so the driver
        # works regardless of the WARP's connection mode. Defaults to "http" so
        # existing installations are unaffected.
        self.protocol = str(config['DEFAULT'].get('Protocol', 'http')).strip().lower()
        self.verify_tls = config.getboolean('DEFAULT', 'VerifyTLS', fallback=False)
        self.baseurl = "{}://{}".format(self.protocol, self.ip)
        if self.protocol == "https" and not self.verify_tls:
            # The WARP ships with a self-signed certificate by default, so
            # certificate verification is off by default. Silence the resulting
            # urllib3 InsecureRequestWarning to keep the log clean.
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        # get general data from WARP-Charger
        version = self.getWARPChargerData("/info/version")
        name = self.getWARPChargerData("/info/name")
        displayname = self.getWARPChargerData("/info/display_name")
        displaynameEV = "EV: Guest EV"

        self._type=name["type"]
        self._serial=name["uid"]

        # enable support for SoC etc. starting with Warp 4
        if self._type>= 'warp4':
            self.enableEVSupport=True

        connection1 = None
        connection2 = None

        self._busServiceName = "{}.http_{:02d}".format(servicename, deviceinstance)
        self._busServiceNameEV = None
        #connection1 = dbus.SystemBus()
        connection1 = get_bus()
        self._dbusservice = VeDbusService(self._busServiceName, connection1, register=False)
        self._dbusServiceEV = None

        self._paths = paths

        logger.debug("%s /DeviceInstance = %d" % (servicename, deviceinstance))

        # Create the management objects, as specified in the ccgx dbus-api document
        self._dbusservice.add_path('/Mgmt/ProcessName', __file__)
        self._dbusservice.add_path('/Mgmt/ProcessVersion', 'Unkown version, and running on Python ' + platform.python_version())
        self._dbusservice.add_path('/Mgmt/Connection', connection)

        # Create the mandatory objects
        self._dbusservice.add_path('/DeviceInstance', deviceinstance)
        self._dbusservice.add_path('/ProductId', 0xFFFF)
        self._dbusservice.add_path('/ProductName', name["display_type"])
        self._dbusservice.add_path('/CustomName', 'EVCS: ' + displayname["display_name"])
        self._dbusservice.add_path('/FirmwareVersion', version['firmware'])
        self._dbusservice.add_path('/Serial',self._serial)
        self._dbusservice.add_path('/HardwareVersion', self._type)
        self._dbusservice.add_path('/Connected', 1)
        self._dbusservice.add_path('/UpdateIndex', 0)
        self._dbusservice.add_path('/Position', self.acposition, writeable=True, onchangecallback=self._handlechangedvalue) # 0: ac out, 1: ac in

        # add path values to dbus
        for path, settings in self._paths.items():
            self._dbusservice.add_path(path, settings['initial'], gettextcallback=settings['textformat'], writeable=True, onchangecallback=self._handlechangedvalue)

        self._dbusservice.register()

        # if we have EV support (starting with WARP 4, then we register an ev deviceinstance
        if self.enableEVSupport:
            mgmtConnection="evcharger:"+str(deviceinstance)
            evId = 0 # can be the evId from the Warp Charger
            self._busServiceNameEV = "{}.ev_{:02d}_{:02d}".format('com.victronenergy.ev', deviceinstance, evId)
            connection2 = get_bus()
            self._dbusServiceEV = VeDbusService(self._busServiceNameEV, connection2, register=False)
            self._dbusServiceEV.add_path('/Mgmt/ProcessName', __file__)
            self._dbusServiceEV.add_path('/Mgmt/ProcessVersion', 'Unkown version, and running on Python ' + platform.python_version())
            self._dbusServiceEV.add_path('/Mgmt/Connection', mgmtConnection)

            # Create the mandatory objects
            self._dbusServiceEV.add_path('/DeviceInstance', deviceinstance*10)
            self._dbusServiceEV.add_path('/ProductId', 0xFFFF)
            self._dbusServiceEV.add_path('/ProductName', name["display_type"])
            self._dbusServiceEV.add_path('/CustomName', displaynameEV)
            self._dbusServiceEV.add_path('/FirmwareVersion', version['firmware'])
            self._dbusServiceEV.add_path('/Serial',self._serial)
            self._dbusServiceEV.add_path('/HardwareVersion', self._type)
            self._dbusServiceEV.add_path('/Connected', 1)
            self._dbusServiceEV.add_path('/UpdateIndex', 0)

            self._dbusServiceEV.add_path('/Status', 0)
            self._dbusServiceEV.add_path('/AtSite', 1),
            self._dbusServiceEV.add_path('/Soc', dbus.Int32(0))
            self._dbusServiceEV.add_path('/TargetSoc', dbus.Int32(0), writeable=True, onchangecallback=self._handlechangedvalueEV)
            self._dbusServiceEV.add_path('/Brand', 'None' )
            self._dbusServiceEV.add_path('/Model', 'None')
            self._dbusServiceEV.add_path('/VIN', 'NA')
            self._dbusServiceEV.add_path('/BatteryCapacity', dbus.Int32(0))
            self._dbusServiceEV.add_path('/ChargingState', 0)
            self._dbusServiceEV.add_path('/RangeToGo', 0)
            self._dbusServiceEV.add_path('/Ac/Voltage', 0)
            self._dbusServiceEV.add_path('/Ac/Current', 0)
            self._dbusServiceEV.add_path('/Ac/Power', 0)
            self._dbusServiceEV.add_path('/Ac/Energy/Forward', 0)
            self._dbusServiceEV.add_path('/Ac/NrOfPhases', 1)
            self._dbusServiceEV.add_path('/Ac/MaxChargeCurrent', 0)
            self._dbusServiceEV.add_path('/Ac/MinChargeCurrent', 0)
            self._dbusServiceEV.add_path('/LastUpdated/Location', 0)
            self._dbusServiceEV.add_path('/LastUpdated/Charging', 0)
            self._dbusServiceEV.add_path('/LastUpdated/EvContact', 0)
            self.EvkWhPerHundred = self._getConfigValue("ev_kwh_per_hundred_kilometer", 21) # default with 21 kWh/km
            self._dbusServiceEV.add_path('/EvkWhPerHundred', self.EvkWhPerHundred,  writeable=True, onchangecallback=self._handlechangedvalueEV)
            self._dbusServiceEV.register()

        # last update
        self._lastUpdate = 0

        # charging time in float
        self._chargingTime = 0.0

        # add _update function 'timer'
        gobject.timeout_add(self._getUpdateInterval() * 1000, self._update)

        # add _signOfLife 'timer' to get feedback in log every 5minutes
        gobject.timeout_add(self._getSignOfLifeInterval()*60*1000, self._signOfLife)

        self._meter_config = None
        self._meter_value_indices = None
        self._energy_import_meter_value_index = None
        self._last_evse_uptime_start = None
        self._last_evse_uptime_start_change = None

        self._dbusConn = dbus.SessionBus() if 'DBUS_SESSION_BUS_ADDRESS' in os.environ else dbus.SystemBus()
        # holds the Victron battery SoC
        self._batterySoC = VeDbusItemImport(self._dbusConn,'com.victronenergy.system', '/Dc/Battery/Soc')
        # holds the Victron active battery minimum SoC limit
        self._batterySoCActiveLimit = VeDbusItemImport(self._dbusConn,'com.victronenergy.system', '/Control/ActiveSocLimit')
        self._EnableAutomaticSoCManagement = self._getConfigValue('EnableAutomaticSoCManagement', True)
        self._batterySoCReserved = self._getConfigValue('batterySoCReserve', 25)
        self._evTargetSoC = int(self._getConfigValue('ev_target_charge_soc', 80))
        self._automaticMode = int(float(self._getConfigValue('AutomaticMode',2) )) # default PV
        self._scheduledMode = int(float(self._getConfigValue('ScheduledMode',7) )) # default Eco + PV
        self._logLevel = str(self._getConfigValue('LogLevel', 'info')).upper()

        logger.info("logLevel: %s" % self._logLevel)
        try:
            logLevelVal=int(getattr(logging,self._logLevel,'INFO'))
            #logger.info("logLevel Value: %i" % logLevelVal)
            logger.setLevel(logLevelVal)
        except Exception as e:
            logger.error ("Wrong loglevel %s" % self._logLevel)
            print (e)

        logger.info("connecting to %s" % self.ip)
        logger.info("HW Type: %s" % self._type)
        logger.info("Serial: %s" % self._serial)
        logger.info("Automatic Mode: %s" % self._automaticMode)
        logger.info("Schedule Mode: %s" % self._scheduledMode)
        logger.info("EnableAutomaticSoCManagement: %s" % self._EnableAutomaticSoCManagement)
        logger.info("Battery SoC additional reserve: %s%%" % self._batterySoCReserved)
        logger.info("EV default target SoC: %s%%" % self._evTargetSoC)

    def _getConfig(self, onlyUser=False):
        if onlyUser:
            userConfig = configparser.ConfigParser()
            userConfig.read(self._configFileLocal)
            return userConfig

        if self._config is not None:
            return self._config

        self._config = configparser.ConfigParser()
        workPath = os.path.dirname(os.path.realpath(__file__))
        #self._config.read(["%s/config.default.ini" % (workPath), "%s/config.ini" % (workPath)])
        self._config.read([self._configFileDefault, self._configFileLocal])

        return self._config

    def _getConfigValue(self, param, default=None):
        logger = logging.getLogger(__name__)
        config = self._getConfig()
        value = None
        try: # try first an default parameter
            value = config.get('DEFAULT',param)
        except Exception as e:
            value = None

        try: # now try to get an HW Version value "warp2", "warp3", "warp4 etc.
            logger.debug("config.get(%s, %s)" %(self._type,param))
            valueType = config.get(self._type,param)
            if valueType:
                value = valueType
        except Exception as e:
            noException=True

        try: # try to get specific value for serial number
            logger.debug("config.get(%s, %s)" %(self._serial,param))
            valueSerial = config.get(self._serial,param)
            if valueSerial:
                value = valueSerial
        except Exception as e:
            noException=True

        if value is None and default is not None:
            value = default

        return value

    def _setConfigValue(self, block, param, newValue):
        logger = logging.getLogger(__name__)
        config = self._getConfig()
        try: # try first to get value from existing config block
            value = config.get(block, param)
        except:
            value = None

        logger.info ("Write to config: %s %s %s" % (block, param, newValue))
        if value is None or value != newValue:
            configUser = self._getConfig(onlyUser=True)
            configUser.set(block,param,newValue)
            with open(self._configFileLocal, 'w') as configfile:
                configUser.write(configfile)
                configfile.close
            self._config=None

    def _getSignOfLifeInterval(self):
        value = self._getConfigValue('SignOfLifeLog')

        if not value:
            value = 0

        return int(value)

    def _getUpdateInterval(self):
        value = self._getConfigValue('UpdateInterval')

        if not value:
            value = 1

        return int(value)

    def _handlechangedvalueEV(self, path, value):
        logger = logging.getLogger(__name__)
        if path == '/EvkWhPerHundred':
            self.EvkWhPerHundred = value
        elif path == '/TargetSoc':
            if value != '':
                evTargetSoC=int(float(value))
                self.setWARPChargerValue('/charge_limits/override_soc', evTargetSoC )
                self.setWARPChargerValue('/charge_limits/restart', 'null')
                self._evTargetSoC = evTargetSoC

    def _handlechangedvalue(self, path, value):
        logger = logging.getLogger(__name__)
        logger.critical("someone else updated %s to %s" % (path, value))

        if path == '/SetCurrent':
            self.setWARPChargerValue("/evse/external_current", {"current": int(float(value) * 1000)})
        elif path == '/AutoStart':
            if value == 0:
                self.setWARPChargerValue("/evse/auto_start_charging", {"auto_start_charging": False})
            else:
                self.setWARPChargerValue("/evse/auto_start_charging", {"auto_start_charging": True})
        elif path == '/Mode':
            logger.info("switching Mode to %i", value)
            if value == 0: # manual
                self.setWARPChargerValue("/power_manager/charge_mode", {"mode": 0}) # fast
            elif value == 1: # automatic
                self.setWARPChargerValue("/power_manager/charge_mode", {"mode": self._automaticMode}) # pv 
            elif value == 2: # scheduled
                self.setWARPChargerValue("/power_manager/charge_mode", {"mode": self._scheduledMode}) # eco + pv 
        elif path == '/StartStop':
            if value == 0:
                self.setWARPChargerValue("/evse/stop_charging", {})
                self.enable_charging = False
                self._updateDBUS('/Status', 24) # stop charging
            else:
                self.setWARPChargerValue("/evse/start_charging", {})
                self.enable_charging = True
                self._updateDBUS('/Status', 21) # start charging
        elif path == '/StartAtBatterySoC':
            if value != '':
                # minimum battery percentage must be reached before the warp charger starts to charge the car by PV 
                batSoc=int(float(value))
                self.setWARPChargerValue("/power_manager/config/battery_target_soc", batSoc )
        elif path == '/Position':
            if value != self.acposition:
                # read user config and write user config
                logger.info("Updating Position to %s" % value)
                self.acposition=int(value)
                self._updateDBUS('/Position',int(float(value)))
                self._setConfigValue(self._serial,"Position", value)

    def setWARPChargerValue(self, path, dat):
        requests.put(url=self.baseurl + path, json=dat, timeout=5, verify=self.verify_tls)

    def getWARPChargerData(self, path):
        return requests.get(url=self.baseurl + path, timeout=5, verify=self.verify_tls).json()

    def _signOfLife(self,logger=logging.getLogger(__name__)):
        self._update_meter_value_id_cache()
        logger.debug("--- Start: sign of life ---")
        logger.debug("Last _update() call: %s" % (self._lastUpdate))
        logger.debug("Last '/Ac/Power': %s" % (self._dbusservice['/Ac/Power']))
        logger.debug("--- End: sign of life ---")
        return True

    def _update_meter_value_id_cache(self):
        self._meter_value_indices = None
        self._energy_import_meter_value_index = None

        config = self.getWARPChargerData("/meters/0/config")

        if config is None or config[1] is None:
            return

        value_ids = self.getWARPChargerData("/meters/0/value_ids")
        if value_ids is None:
            return

        if self._meter_value_indices is None:
            self._meter_value_indices = [0] * len(index_map)

        for i, tup in enumerate(index_map):
            _, mvID = tup
            try:
                self._meter_value_indices[i] = value_ids.index(mvID)
            except ValueError:
                self._meter_value_indices[i] = None

        try:
            self._energy_import_meter_value_index = value_ids.index(EnergyActiveLSumImport)
        except ValueError:
            try:
                self._energy_import_meter_value_index = value_ids.index(EnergyActiveLSumImExSum)
            except ValueError:
                pass

    def _updateDBUS(self, path, value):
        try:
            if self._dbusservice[path] != value:
              #  print ("updating: ", path, " with: ", value)
                if path == "/UpdateIndex":
                    if self._valuesUpdated == True:
                        # increment UpdateIndex - to show that new data is available
                        index = self._dbusservice['/UpdateIndex'] + 1  # increment index
                        if index > 255:   # maximum value of the index
                            index = 0       # overflow from 255 to 0
                        self._dbusservice[path] = index
                        self._valuesUpdated = False
                else:
                    self._dbusservice[path] = value
                    self._valuesUpdated = True
        except Exception as e:
            print (e)
            return False
    
        return True

    def _updateDBUSEV(self, path, value):
        try:
            if self.enableEVSupport:
                if self._dbusServiceEV[path] != value:
                  #  print ("updating: ", path, " with: ", value)
                    if path == "/UpdateIndex":
                        if self._valuesUpdatedEV==True:
                            # increment UpdateIndex - to show that new data is available
                            index = self._dbusServiceEV['/UpdateIndex'] + 1  # increment index
                            if index > 255:   # maximum value of the index
                                index = 0       # overflow from 255 to 0
                            self._dbusServiceEV[path] = index
                            self._valuesUpdatedEV = False
                    else:
                        self._dbusServiceEV[path] = value
                        self._valuesUpdatedEV = True
        except Exception as e:
            print (e)
            return False
    
        return True

    def _update(self):
        try:
            logger = logging.getLogger(__name__)
            if self._meter_value_indices is None:
                self._update_meter_value_id_cache()

            # Cache evse_uptime_start changes to not have to download evse/low_level_state
            lls = self.getWARPChargerData("/evse/low_level_state")
            es = self.getWARPChargerData("/evse/state")

            # get active phases used and requested phases (needs >= Warp3)
            phases_current = lls['phases_current']
            phases_requested = lls['phases_requested']

            self._updateDBUS('/NrOfPhases', phases_current)
            if self.enableEVSupport:
                self._updateDBUSEV('/Ac/NrOfPhases', phases_current)

            phases_message=0
            if phases_current != phases_requested:
                # 22 = switch to 3 phases 23 switch to 1 phase
                phases_message = 22 if phases_current < phases_requested else 23

            # read out meter values (only WARP Pro Charger)
            energy_import = float('nan')
            if self._meter_value_indices is not None:
                # read meter data
                values = self.getWARPChargerData("/meters/0/values")
                if values is not None:
                    for i, idx in enumerate(self._meter_value_indices):
                        if idx is None:
                            continue
                        # we must proof if the charger is connected by 3 phases then we must divide the current by 3 is the sum of all phases
                        if index_map[i][0] == "/Current":
                            values[idx]=values[idx]/phases_current # we must divide the current sum with the count of phases used
                        if index_map[i][0] == "/Ac/Voltage":
                            values[idx]=int(values[idx])
                        self._updateDBUS(index_map[i][0], values[idx])

                    if self._energy_import_meter_value_index is not None:
                        energy_import = values[self._energy_import_meter_value_index]

            # read mode stuff
            pmcm = self.getWARPChargerData("/power_manager/charge_mode")
            if pmcm is not None:
                if pmcm["mode"] == 0: # fast
                    self._updateDBUS('/Mode', 0)
                elif pmcm["mode"] == 1: # disabled
                    self._updateDBUS('/Mode', 0)
                    self._updateDBUS('/StartStop', 0)
                elif pmcm["mode"] == 2 or pmcm["mode"] == 3: # pv / pv+min
                    self._updateDBUS('/Mode', 1) # automatic
                elif pmcm["mode"] == 7:  # pv + eco
                    self._updateDBUS('/Mode', 2) # scheduled

            cc = self.getWARPChargerData("/charge_tracker/current_charge")
            if cc is not None:
                # ut = uptime of the Wallbox
                ut = lls["uptime"] # ms
                # evse_uptime_start is the timepoint where a car was connected to the wallbox
                evse_uptime_start = cc["evse_uptime_start"]
                sessionTime = int((ut - evse_uptime_start) / 1000)

                # charging_time is everytime 0, so we can't use it
                ct=lls["charging_time"]
                tssc=lls["time_since_state_change"]
                iec61851_state=es['iec61851_state']
               
                if iec61851_state == 0: # disconnected, no car is connected
                    self._chargingTime = 0
                    sessionTime=0
                    if self._evConnected == True:
                        # if our last state was connected and now we are disconnected, we reset the charg_manager mode to the default of power_manager
                        self.setWARPChargerValue("/power_manager/charge_mode", {"mode": 4})
                        self._evConnected = False
                        self._evTargetSoC = int(self._getConfigValue('ev_target_charge_soc', 80))
                        if self.enableEVSupport:
                            self._updateDBUSEV('/TargetSoc', dbus.Int32(self._evTargetSoC))
                        #Todo Reset all other EV values!
                elif iec61851_state == 1: # connected
                    if self._evConnected == False:
                        self._evConnected = True
                elif iec61851_state == 2: # charging
                    if tssc is not None:
                        self._chargingTime = tssc / 1000

                temperature=float(lls["temperature"] / 100)
                self._updateDBUS('/PCB/Temperature', temperature)

                # TODO fetch evse/low_level_state["time_since_state_change"]
                # if self._last_evse_uptime_start is None and evse_uptime_start is not 0
                # That means that the script restarted while charging
                
                if self._last_evse_uptime_start != evse_uptime_start:
                    self._last_evse_uptime_start = evse_uptime_start
                    self._last_evse_uptime_start_change = time.time()

                self._updateDBUS('/ChargingTime', self._chargingTime)
                self._updateDBUS('/Session/Time', sessionTime)
                self._updateDBUS('/Ac/Energy/Forward', float(energy_import)) # calculate charged energy
                self._updateDBUSEV('/Ac/Energy/Forward', float(energy_import)) # calculate charged energy
                self._updateDBUS('/Session/Energy', float(energy_import - cc["meter_start"])) # calculate charged energy
                self._updateDBUSEV('/Ac/Power', self._dbusservice['/Ac/Power']) # calculate charged energy

            # Warp Charger statoniary battery SoC Limit to after which the box start to load the car

            pmcnf = self.getWARPChargerData("/power_manager/config")

            startFirstBatMinSoC=-1
            battery_mode=0

            if pmcnf is not None:
                batteryMode = float(pmcnf['battery_mode'])
                startFirstBatMinSoC = float(pmcnf['battery_target_soc'])

            batterySoC=self._batterySoC.get_value()
            if batterySoC is None:
                batterySoC = -1
            batterySoCMin=self._batterySoCActiveLimit.get_value()
            if batterySoCMin is None:
                batterySoCMin = -1

            try:
                batteryTargetMinSoC = batterySoCMin + self._batterySoCReserved
            except:
                batteryTargetMinSoC = startFirstBatMinSoC

            if (batteryTargetMinSoC > 100):
                batteryTargetMinSoC=100

            if self._EnableAutomaticSoCManagement:
                if float(batteryTargetMinSoC) != float(startFirstBatMinSoC):
                    # we update the minimum battery SoC
                    logger.info("adjust battery_target_soc from %s%% to %s%%" % (startFirstBatMinSoC, batteryTargetMinSoC))
                    self.setWARPChargerValue('/power_manager/config/battery_target_soc',int(batteryTargetMinSoC))
                    startFirstBatMinSoC=batteryTargetMinSoC
                self._updateDBUS('/StartAtBatterySoC', startFirstBatMinSoC) # SoC battery must reached before Warp start to charge the car, when battery_mode = 2

            if self.enableEVSupport:
                ev = self.getWARPChargerData("/ev/state")
                cl = self.getWARPChargerData("/charge_limits/state")
                cla = self.getWARPChargerData("/charge_limits/active_limits")

                self._updateDBUSEV('/LastUpdated/EvContact', time.time())
                self._updateDBUSEV('/LastUpdated/Charging', self._chargingTime)
#               self._updateDBUSEV('/Session/Time', sessionTime)
                self._updateDBUSEV('/Ac/Energy/Forward', float(energy_import)) # calculate charged energy

                evCapacity=ev['capacity']
                if evCapacity is None and evCapacity == -1:
                    evCapacity=0
                self._updateDBUSEV('/BatteryCapacity', evCapacity)  # SoC of car

                evName = ev['name']
                if evName is not None:
                    self._updateDBUSEV('/CustomName', ("EV: " + evName))  # SoC of car
                    brandType=evName.split(' ',2)
                    if len(brandType) >= 2:
                        self._updateDBUSEV('/Brand', brandType[0]) # brand of car 
                        self._updateDBUSEV('/Model', brandType[1]) # model of car
                    else:
                        self._updateDBUSEV('/Brand', "Unknown") # brand of car 
                        self._updateDBUSEV('/Model', "Unknown") # model of car

                else:
                    self._updateDBUSEV('/CustomName', "EV: Guest EV")  # SoC of car
                    self._updateDBUSEV('/Brand', "Unknown") # brand of car 
                    self._updateDBUSEV('/Model', "Unknown") # model of car
                
                VIN = ev['mac']
                if VIN is not None:
                    self._updateDBUSEV('/VIN', VIN)
                else:
                    self._updateDBUSEV('/VIN', 'None')

                EVSoC = int(-1)
                rangeInKM=int(0)
                if ev['soc'] is not None:
                    EVSoC =  int(float(ev['soc'])) # SoC of car battery
                    logger.debug("EVSoC: %i%%", EVSoC)
                    rangeInKM = float(evCapacity*EVSoC/self.EvkWhPerHundred)
                self._updateDBUSEV('/RangeToGo', rangeInKM)
                self._updateDBUSEV('/Soc', EVSoC)  # SoC of car

                if batterySoC >= 95:
                    logger.info("reconfigure ev target_soc from %s%% to %s%%" % (self._evTargetSoC, 100) )
                    self._evTargetSoC = int(100)

                activeSoCLimit=int(cla['soc_pct'])

                if self._evTargetSoC and self._evTargetSoC > -1 and float(activeSoCLimit) != float(self._evTargetSoC):
                   logger.info("adjust ev target_soc from %s%% to %s%%" % (activeSoCLimit, self._evTargetSoC) )
                   self.setWARPChargerValue('/charge_limits/override_soc', self._evTargetSoC)  # SoC of car
                   self.setWARPChargerValue('/charge_limits/restart', 'null')
                self._updateDBUSEV('/TargetSoc', self._evTargetSoC)

            esl = self.getWARPChargerData("/evse/slots")
            if esl is not None:
                # see slot_map for the names of the slots
                # Slot 0 = Supply cable , Slot 1 = Charging cable, Slot 4 = manual, Slot 5 = Configuration, Slot 8 = external control
                MaxCableCurrent = float(esl[0]["max_current"]) if esl[0]["max_current"] < esl[1]["max_current"] else float(esl[1]["max_current"])
                ConfigCurrent = float(esl[5]["max_current"])
                # select the lowest current available first by cable and then by configuration. Remeber configuration can be 32A because of unlimited interpretation...
                MaxCurrentAllowed = MaxCableCurrent if MaxCableCurrent < ConfigCurrent else ConfigCurrent

                self._updateDBUS('/MaxCurrent', float(MaxCurrentAllowed / 1000.0))
                self._updateDBUS('/SetCurrent', float(esl[8]["max_current"] / 1000.0) if esl[8]["max_current"] < MaxCurrentAllowed else float(MaxCurrentAllowed / 1000.0) ) # external config slot
                self._updateDBUS('/AutoStart', 0 if esl[4]["clear_on_disconnect"] else 1 ) # autostart/button slot
               
                # blockingState is the DBUS-Value which is displayed in the GUI:
                # Warp slot x with active = true and max_current = 0 Ampere (means blocking)
                blockingState=6 # 6 = waiting to start; is our default
                blockingState=1 # 1 = connected; is our default
                # first step in this logic is: authenticate an user / car before the next states can kick in ...
                if esl[6]['active'] == True and esl[6]['max_current']==0: # waiting for user / NFC / Autoload / ISO ...
                        blockingState = 5 # waiting for RFID / User
                else: #
                    for i in [3-5,8-17]: # slots which can disable loading and doesn't fit to the other Venus evse modes
                        if esl[i]['active'] == True and esl[i]['max_current']==0: # waiting for 4 =  manual activation, 8 = external, 12 = Limit ...
                            blockingState = 6 # waiting for start 
                        
                    # check if power management is waiting for PV, Charge Plan, or ...
                    if esl[7]['active'] == True and esl[7]['max_current']==0: # waiting for power management => PV, Charge Plan (ECO), ...
                            blockingState = 4 # waiting for Sun (power management)
                    # ... filling first the battery, before the car can be loaded by PV excess
                    if blockingState == 4 and batteryMode == 2 and batterySoC < startFirstBatMinSoC: # if power management has blocked and minimum soc mode is active and battery SoC has not reached the minimum SoC in WARP Charger yet 
                        blockingState = 7 # waiting for SoC 
                    if esl[12]['active'] == True and esl[12]['max_current']==0: # charge or energy limit
                            blockingState = 20 # 

    #Dbus /Status   => /evse/state
    #0  = Disconnected => 0
    #1  = Connected => 2
    #2  = Charging => 3
    #3  = Charged
    #4  = Waiting for Sun
    #5  = Waiting for RFID
    #6  = Waiting for start => 1
    #7  = LOW SoC
    #8  = Ground fault
    #9  = Welded contacts
    #10 = CP Input shorted
    #11 = Residual current detected
    #12 = Under Voltage
    #13 = Overvoltage detected
    #14 = Overheating detected
    #15 - 19 Reserved
    #20 = Charging limit
    #21 = Start Charging
    #22 = Switching to 3-phase
    #23 = Switching to 1-phase
    #24 = Stop charging


            energy_loaded = self._dbusservice['/Session/Energy']

            if es["charger_state"] == 0: # not connected
                self._updateDBUS('/Status', 0) # not connected
                self._updateDBUSEV('/ChargingState', 255) # Unavailable
            elif es["charger_state"] == 1: # Wallbox Waiting for charge release - wait for ok
                self._updateDBUS('/Status', blockingState) # waiting for start
                self._updateDBUSEV('/ChargingState', 0) # Not charging
            elif es["charger_state"] == 2: # Wallbox is ready to charge but car is only connected (maybe finished?)
                # ready to charge is reported, when the Wallbox will load but the car don't like to load (battery full etc.)
                #self._updateDBUS('/Status', 6) # waiting for start - car is blocking
                if self.enableEVSupport:
                    if (( cl['target_soc_pct'] <= EVSoC) or (energy_loaded > 0 and (EVSoC > 75.0 or EVSoC == -1)) ): # because of calculation differences we assume 75% is the new 80% ;-)
                        self._updateDBUS('/Status', 3) # charged
                        self._updateDBUSEV('/ChargingState', 244) # Sustain
                else:
                    self._updateDBUS('/Status', 1) # Connected - car is blocking
                    self._updateDBUSEV('/ChargingState', 250) # Blocked
            elif es["charger_state"] == 3: # charging
                self._updateDBUS('/Status', 2) # charging
                self._updateDBUSEV('/ChargingState', 3) # Charging
            elif es["charger_state"] == 4: # error
                self._updateDBUSEV('/ChargingState', 255) # Unavailable
                if es["error_state"] == 2:
                    self._updateDBUS('/Status', 8) # PLACEHOLDER: ground test error
                elif es["error_state"] == 3:
                    self._updateDBUS('/Status', 11) # residual current
                elif es["error_state"] == 4:
                    self._updateDBUS('/Status', 9) # welded contacts
                elif es["error_state"] == 5:
                    self._updateDBUS('/Status', 10) # communication error
                else:
                    self._updateDBUS('/Status', 8) # PLACEHOLDER: ground test error
            else:
                self._updateDBUS('/Status', 8) # PLACEHOLDER: ground test error
                self._updateDBUSEV('/ChargingState', 255) # Unavailable

            # phase shift is checked here, because i don't know which state is available at moment of switching, so we do it here ...
            if phases_message > 0:
                self._updateDBUS('/Status', phases_message)

            if not self.enable_charging:
                self._updateDBUS('/StartStop', 0)
            else:
                self._updateDBUS('/StartStop', 1)

            # logger
            logger.debug("Wallbox Consumption (/Ac/Power): %s" % (self._dbusservice['/Ac/Power']))
            logger.debug("Wallbox Forward (/Ac/Energy/Forward): %s" % (self._dbusservice['/Ac/Energy/Forward']))
            logger.debug("---")

            self._updateDBUS('/UpdateIndex', None)
            self._updateDBUSEV('/UpdateIndex', None)

            # update lastupdate vars
            self._lastUpdate = time.time()

            #TODO: missing values
            """
            '/PCB/Temperature',
            '/MCU/Temperature',
            '/Handle/Temperature',
            '/History/ChargingCycles',
            '/History/ConnectorCycles',
            '/History/Ac/Energy/Forward',
            '/History/Uptime',
            '/History/ChargingTime',
            '/History/Alerts',
            '/History/AverageStartupTemperature',
            '/History/AbortedChargingCycles',
            '/History/ThermalFoldbacks'
            """

        except Exception as e:
            logger.critical('Error at %s', '_update', exc_info=e)
            logger.critical(e)

        # return true, otherwise add_timeout will be removed from GObject - see docs http://library.isr.ist.utl.pt/docs/pygtk2reference/gobject-functions.html#function-gobject--timeout-add
        return True

def setup_custom_logger(name):
    formatter = logging.Formatter(fmt='%(asctime)s,%(msecs)d %(name)s - %(levelname)s - %(module)s - %(message)s')

    handler = logging.StreamHandler()
    handler.setFormatter(formatter)

    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    return logger

def main():
    # configure logger
    logging.basicConfig(  format='%(asctime)s,%(msecs)d %(name)s - %(levelname)s - %(module)s - %(message)s',
                          datefmt='%Y-%m-%d %H:%M:%S',
                          level=logging.INFO,
                          handlers=[
                              #logging.FileHandler("%s/current.log" % (os.path.dirname(os.path.realpath(__file__)))),
                              logging.StreamHandler()
                          ]
                        )
    logger = logging.getLogger(__name__)
    #logger = setup_custom_logger(__name__)

    try:
        logger.info("Start")

        from dbus.mainloop.glib import DBusGMainLoop
        # Have a mainloop, so we can send/receive asynchronous calls to and from dbus
        DBusGMainLoop(set_as_default=True)

        # formatting
        _kwh = lambda p, v: (str(round(v, 2)) + 'kWh')
        _a = lambda p, v: (str(round(v, 1)) + 'A')
        _w = lambda p, v: (str(round(v, 1)) + 'W')
        _v = lambda p, v: (str(round(v, 1)) + 'V')
        _degC = lambda p, v: (str(v) + '°C')
        _s = lambda p, v: (str(v) + 's')
        _n = lambda p, v: (str(v))

        # start our main-service
        pvac_output = DbusWARPChargerService(
          servicename='com.victronenergy.evcharger',
          paths={
            '/Ac/Power': {'initial': 0, 'textformat': _w},
            '/Ac/L1/Power': {'initial': 0, 'textformat': _w},
            '/Ac/L2/Power': {'initial': 0, 'textformat': _w},
            '/Ac/L3/Power': {'initial': 0, 'textformat': _w},
            '/Ac/Voltage': {'initial': 0, 'textformat': _v},
            '/Ac/Frequency': {'initial': 0, 'textformat': _v},
            '/Ac/Energy/Forward': {'initial': 0, 'textformat': _kwh},
            '/Session/Energy': {'initial': 0, 'textformat': _kwh},
            '/NrOfPhases': {'initial': 0, 'textformat': _n},

            '/Current': {'initial': 0, 'textformat': _a},
            '/MaxCurrent': {'initial': 0, 'textformat': _a},
            '/SetCurrent': {'initial': 0, 'textformat': _a},

            '/AutoStart': {'initial': 0, 'textformat': _n},
            '/ChargingTime': {'initial': 0, 'textformat': _s},
            '/Session/Time': {'initial': 0, 'textformat': _s},
            '/Mode': {'initial': 0, 'textformat': _n},
            '/StartStop': {'initial': 0, 'textformat': _n},
            '/Status': {'initial': 0, 'textformat': _n},

            '/StartAtBatterySoC': {'initial': -1, 'textformat': _n},
            '/PCB/Temperature': {'initial': 0, 'textformat': _degC},

            #/GxAutoMode/Enabled
            #/GxAutoMode/Source
            #/EnableDisplay
            #/NrOfPhases
          },
          logger=logger
        )

        logger.info('Connected to dbus, and switching over to gobject.MainLoop() (= event based)')
        mainloop = gobject.MainLoop()
        mainloop.run()
    except Exception as e:
        logger.critical('Error at %s', 'main', exc_info=e)

if __name__ == "__main__":
    main()
