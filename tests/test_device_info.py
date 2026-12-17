"""Tests for the device_info module."""

from unittest.mock import AsyncMock, patch

import pytest
import yaml

from philips_airctrl.device_info import (
    CONTROL_FIELD_KEYS,
    DEVICE_FIELD_KEYS,
    DEVICE_FIELDS,
    FILTER_FIELD_KEYS,
    SENSOR_FIELD_KEYS,
    DeviceInfoExtractor,
    analyze_capabilities,
    generate_ha_config,
    get_field_category,
)
from philips_airctrl.models import DeviceReport, FieldDefinition


class TestGetFieldCategory:
    def test_device_fields(self):
        for key in DEVICE_FIELD_KEYS:
            assert get_field_category(key) == "device"

    def test_sensor_fields(self):
        for key in SENSOR_FIELD_KEYS:
            assert get_field_category(key) == "sensors"

    def test_control_fields(self):
        for key in CONTROL_FIELD_KEYS:
            assert get_field_category(key) == "controls"

    def test_filter_fields(self):
        for key in FILTER_FIELD_KEYS:
            assert get_field_category(key) == "filters"

    def test_unknown_field(self):
        assert get_field_category("unknown_key") == "system"
        assert get_field_category("Runtime") == "system"


class TestAnalyzeCapabilities:
    def test_empty_status(self):
        caps = analyze_capabilities({})
        assert caps.has_humidifier is False
        assert caps.has_purifier is False
        assert caps.has_pm25_sensor is False
        assert caps.filter_types == []

    def test_full_status(self):
        status = {
            "D03128": 50,  # has_humidifier (humidity_target)
            "D0312B": True,  # has_purifier + has_humidifier (humidifying)
            "D03221": 15,  # has_pm25_sensor
            "D03125": 56,  # has_humidity_sensor
            "D03120": 3,  # has_allergen_sensor + has_allergen_mode
            "D03122": 5,  # has_gas_sensor
            "D03105": 80,  # has_display
            "D03110": 2,  # has_timer
            "D03182": True,  # has_schedule
            "D03103": 1,  # has_child_lock
            "D0311F": True,  # has_sleep_mode
            "D03211": True,  # has_turbo_mode
            "D03240": True,  # has_bacteria_virus_mode
            "D0520D": 456,  # nanoprotect_prefilter
            "D0540E": 3489,  # nanoprotect_filter
        }
        caps = analyze_capabilities(status)
        assert caps.has_humidifier is True
        assert caps.has_purifier is True
        assert caps.has_pm25_sensor is True
        assert caps.has_humidity_sensor is True
        assert caps.has_allergen_sensor is True
        assert caps.has_gas_sensor is True
        assert caps.has_display is True
        assert caps.has_timer is True
        assert caps.has_schedule is True
        assert caps.has_child_lock is True
        assert caps.has_sleep_mode is True
        assert caps.has_turbo_mode is True
        assert caps.has_allergen_mode is True
        assert caps.has_bacteria_virus_mode is True
        assert "nanoprotect_prefilter" in caps.filter_types
        assert "nanoprotect_filter" in caps.filter_types

    def test_pm25_via_gen1(self):
        caps = analyze_capabilities({"pm25": 15})
        assert caps.has_pm25_sensor is True

    def test_display_via_d0312d(self):
        caps = analyze_capabilities({"D0312D": 50})
        assert caps.has_display is True

    def test_gen1_capabilities(self):
        status = {
            "func": "PH",
            "pm25": 15,
            "rh": 56,
            "iaql": 3,
            "tvoc": 5,
            "aqil": 80,
            "dt": 2,
            "cl": True,
            "err": 0,
            "fltsts0": 200,
            "fltsts1": 300,
            "fltsts2": 400,
            "wicksts": 500,
        }
        caps = analyze_capabilities(status)
        assert caps.has_humidifier is True
        assert caps.has_purifier is True
        assert caps.has_pm25_sensor is True
        assert caps.has_humidity_sensor is True
        assert caps.has_allergen_sensor is True
        assert caps.has_gas_sensor is True
        assert caps.has_display is True
        assert caps.has_timer is True
        assert caps.has_child_lock is True
        assert caps.has_allergen_mode is True
        assert caps.has_bacteria_virus_mode is True
        assert "pre_filter" in caps.filter_types
        assert "hepa_filter" in caps.filter_types
        assert "carbon_filter" in caps.filter_types
        assert "wick_filter" in caps.filter_types

    def test_schedule_via_d03r81(self):
        caps = analyze_capabilities({"D03R81": "AAECAwQ="})
        assert caps.has_schedule is True

    def test_child_lock_via_d01213(self):
        caps = analyze_capabilities({"D01213": 1})
        assert caps.has_child_lock is True


class TestGenerateHAConfig:
    def test_basic(self):
        status = {"D01S05": "AC4220", "D01S03": "Living Room", "DeviceId": "abc123"}
        config = generate_ha_config("192.168.1.100", status)

        assert config.platform == "philips_airpurifier"
        assert config.host == "192.168.1.100"
        assert config.name == "Living Room"
        assert config.model == "AC4220"
        assert config.unique_id == "abc123"
        assert config.device_info.name == "Living Room"
        assert config.device_info.manufacturer == "Philips"

    def test_with_purifier(self):
        status = {"D0312B": True}
        config = generate_ha_config("192.168.1.100", status)
        assert "fan_speed" in config.supported_features
        assert "power" in config.supported_features

    def test_with_humidifier(self):
        status = {"D03128": 50}
        config = generate_ha_config("192.168.1.100", status)
        assert "humidity_target" in config.supported_features

    def test_with_display(self):
        status = {"D03105": 80}
        config = generate_ha_config("192.168.1.100", status)
        assert "display_brightness" in config.supported_features

    def test_with_pm25_sensor(self):
        status = {"D03221": 15}
        config = generate_ha_config("192.168.1.100", status)
        assert len(config.sensors) == 1
        assert config.sensors[0].name == "PM2.5"
        assert config.sensors[0].key == "D03221"

    def test_with_humidity_sensor(self):
        status = {"D03125": 56}
        config = generate_ha_config("192.168.1.100", status)
        assert any(s.name == "Humidity" for s in config.sensors)
        assert any(s.key == "D03125" for s in config.sensors)

    def test_with_nanoprotect_filter(self):
        status = {"D0540E": 3489}
        config = generate_ha_config("192.168.1.100", status)
        assert any(s.name == "NanoProtect Filter" for s in config.sensors)

    def test_defaults_without_info(self):
        config = generate_ha_config("192.168.1.100", {})
        assert config.name == "Air Purifier"
        assert config.model == "Unknown"
        assert config.unique_id == "philips_192_168_1_100"

    def test_sw_hw_version_defaults(self):
        config = generate_ha_config("192.168.1.100", {})
        assert config.device_info.sw_version == "Unknown"
        assert config.device_info.hw_version == "Unknown"

    def test_no_filter_sensor_for_prefilter_only(self):
        status = {"D0520D": 456}  # nanoprotect_prefilter only
        config = generate_ha_config("192.168.1.100", status)
        # Only nanoprotect_filter creates a sensor, not prefilter
        assert not any(s.name == "NanoProtect Filter" for s in config.sensors)

    def test_gen1_config(self):
        status = {
            "modelid": "AC1234",
            "name": "Bedroom",
            "swversion": "1.0.0",
            "pm25": 15,
            "rh": 50,
            "func": "P",
        }
        config = generate_ha_config("192.168.1.100", status)
        assert config.model == "AC1234"
        assert config.name == "Bedroom"
        assert config.device_info.sw_version == "1.0.0"
        assert any(s.key == "pm25" for s in config.sensors)
        assert any(s.key == "rh" for s in config.sensors)


class TestDeviceInfoExtractor:
    def test_init(self):
        extractor = DeviceInfoExtractor("192.168.1.100", 5683)
        assert extractor.host == "192.168.1.100"
        assert extractor.port == 5683

    def test_init_default_port(self):
        extractor = DeviceInfoExtractor("192.168.1.100")
        assert extractor.port == 5683

    @pytest.mark.asyncio
    async def test_get_device_info(self):
        mock_client = AsyncMock()
        mock_client.get_status.return_value = (
            {
                "D01S03": "Living Room",
                "D01S05": "AC4220",
                "D03102": True,
                "D03103": 1,
                "D03221": 15,
                "D0540E": 3489,
                "UnknownField": "test",
            },
            120,
        )

        with patch("philips_airctrl.device_info.Client.create", return_value=mock_client):
            extractor = DeviceInfoExtractor("192.168.1.100")
            report = await extractor.get_device_info()

        assert isinstance(report, DeviceReport)
        assert report.connection.host == "192.168.1.100"
        assert report.connection.max_age == 120
        assert "device_name" in report.device
        assert "model_number" in report.device
        assert "power" in report.controls
        assert "child_lock" in report.controls
        assert "pm25" in report.sensors
        assert "nanoprotect_filter_remaining" in report.filters
        assert "UnknownField" in report.system
        assert report.system["UnknownField"].description == "Unknown field"
        mock_client.shutdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_device_info_shutdown_on_error(self):
        mock_client = AsyncMock()
        mock_client.get_status.side_effect = Exception("connection failed")

        with (
            patch("philips_airctrl.device_info.Client.create", return_value=mock_client),
            pytest.raises(Exception, match="connection failed"),
        ):
            extractor = DeviceInfoExtractor("192.168.1.100")
            await extractor.get_device_info()

        mock_client.shutdown.assert_called_once()

    @pytest.mark.parametrize("transports", [None, ["simple6"]])
    async def test_get_device_info_forwards_transports(self, transports):
        mock_client = AsyncMock()
        mock_client.get_status.return_value = ({"D01S05": "HU5710/00"}, 60)

        with patch(
            "philips_airctrl.device_info.Client.create",
            new_callable=AsyncMock,
            return_value=mock_client,
        ) as mock_create:
            extractor = DeviceInfoExtractor("192.168.1.100", 5683, transports=transports)
            await extractor.get_device_info()

        mock_create.assert_awaited_once_with(host="192.168.1.100", port=5683, transports=transports)

    def test_export_json_pretty(self):
        from philips_airctrl.models import ConnectionInfo

        extractor = DeviceInfoExtractor("192.168.1.100")
        report = DeviceReport(
            connection=ConnectionInfo(host="192.168.1.100", port=5683, max_age=60),
        )
        json_str = extractor.export_json(report, pretty=True)
        assert "192.168.1.100" in json_str
        assert "\n" in json_str  # Pretty printed

    def test_export_json_compact(self):
        from philips_airctrl.models import ConnectionInfo

        extractor = DeviceInfoExtractor("192.168.1.100")
        report = DeviceReport(
            connection=ConnectionInfo(host="192.168.1.100", port=5683, max_age=60),
        )
        json_str = extractor.export_json(report, pretty=False)
        assert "192.168.1.100" in json_str

    def test_export_yaml(self):
        from philips_airctrl.models import ConnectionInfo

        extractor = DeviceInfoExtractor("192.168.1.100")
        report = DeviceReport(
            connection=ConnectionInfo(host="192.168.1.100", port=5683, max_age=60),
        )
        yaml_str = extractor.export_yaml(report)
        data = yaml.safe_load(yaml_str)
        assert data["connection"]["host"] == "192.168.1.100"


class TestDeviceFieldsDefinitions:
    def test_all_fields_have_required_attributes(self):
        for _key, field in DEVICE_FIELDS.items():
            assert isinstance(field, FieldDefinition)
            assert field.name
            assert field.type in ("string", "integer", "boolean")
            assert field.description

    def test_field_count(self):
        assert len(DEVICE_FIELDS) > 90
