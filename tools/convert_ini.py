import sys

CRC_TABLE = [
    0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00,
    0x2800, 0xE401, 0xA001, 0x6C00, 0x7800, 0xB401,
    0x5000, 0x9C01, 0x8801, 0x4400,
]

def CRC16(buf):
    if len(buf) == 0:
        return b''
    crc = 0xffff
    for byte in buf:
        crc = CRC_TABLE[(byte ^ crc) & 0xf] ^ (crc >> 4)
        crc = CRC_TABLE[((byte >> 4) ^ crc) & 0xf] ^ (crc >> 4)
    return crc.to_bytes(2, 'little')

WIFI_CHANNELS = [
    *range(1, 15),
    *range(36, 68, 4),
    *range(100, 148, 4),
    *range(149, 169, 4)
]

FIELDS = {
    'marlin3': {
        'bt_config_rf': [
            ('g_GainValue_A', 6, 2),
            ('g_ClassicPowerValue_A', 10, 2),
            ('g_LEPowerValue_A', 16, 2),
            ('g_BRChannelpwrvalue_A', 8, 2),
            ('g_EDRChannelpwrvalue_A', 8, 2),
            ('g_LEChannelpwrvalue_A', 8, 2),
            ('g_GainValue_B', 6, 2),
            ('g_ClassicPowerValue_B', 10, 2),
            ('g_LEPowerValue_B', 16, 2),
            ('g_BRChannelpwrvalue_B', 8, 2),
            ('g_EDRChannelpwrvalue_B', 8, 2),
            ('g_LEChannelpwrvalue_B', 8, 2),
            ('LE_fix_powerword', 1, 2),
            ('Classic_pc_by_channel', 1, 1),
            ('LE_pc_by_channel', 1, 1),
            ('RF_switch_mode', 1, 1),
            ('Data_Capture_Mode', 1, 1),
            ('Analog_IQ_Debug_Mode', 1, 1),
            ('RF_common_rfu_b3', 1, 1),
            ('RF_common_rfu_w', 5, 4),
        ],
        'bt_config_pskey': [
            ('device_class', 1, 4),
            ('feature_set', 16, 1),
            ('device_addr', 6, 1),
            ('comp_id', 1, 2),
            ('g_sys_uart0_communication_supported', 1, 1),
            ('cp2_log_mode', 1, 1),
            ('LogLevel', 1, 1),
            ('g_central_or_perpheral', 1, 1),
            ('Log_BitMask', 1, 2),
            ('super_ssp_enable', 1, 1),
            ('common_rfu_b3', 1, 1),
            ('common_rfu_w', 2, 4),
            ('le_rfu_w', 2, 4),
            ('lmp_rfu_w', 2, 4),
            ('lc_rfu_w', 2, 4),
            ('g_wbs_nv_117', 1, 2),
            ('g_wbs_nv_118', 1, 2),
            ('g_nbv_nv_117', 1, 2),
            ('g_nbv_nv_118', 1, 2),
            ('g_sys_sco_transmit_mode', 1, 1),
            ('audio_rfu_b1', 1, 1),
            ('audio_rfu_b2', 1, 1),
            ('audio_rfu_b3', 1, 1),
            ('audio_rfu_w', 2, 4),
            ('g_sys_sleep_in_standby_supported', 1, 1),
            ('g_sys_sleep_master_supported', 1, 1),
            ('g_sys_sleep_slave_supported', 1, 1),
            ('power_rfu_b1', 1, 1),
            ('power_rfu_w', 2, 4),
            ('win_ext', 1, 4),
            ('edr_tx_edr_delay', 1, 1),
            ('edr_rx_edr_delay', 1, 1),
            ('tx_delay', 1, 1),
            ('rx_delay', 1, 1),
            ('bb_rfu_w', 2, 4),
            ('agc_mode', 1, 1),
            ('diff_or_eq', 1, 1),
            ('ramp_mode', 1, 1),
            ('modem_rfu_b1', 1, 1),
            ('modem_rfu_w', 2, 4),
            ('BQB_BitMask_1', 1, 4),
            ('BQB_BitMask_2', 1, 4),
            ('bt_coex_threshold', 8, 2),
            ('other_rfu_w', 2, 4),
        ],
        'wifi_board_config': [
            [
                ('Major', 1, 2),
                ('Minor', 1, 2),
                ('Calibration_Bypass', 1, 2),
                ('2G_Chain_Mask', 1, 1),
                ('5G_Chain_Mask', 1, 1),
                ('DPD_LUT_idx', 8, 1),
                ('TPC_Goal_Chain0', 8, 2),
                ('TPC_Goal_Chain1', 8, 2),
                ('2G_LUT_0', 4, 1),
                ('2G_LUT_1', 4, 1),
                ('2G_LUT_2', 4, 1),
                ('2G_LUT_3', 4, 1),
                ('2G_LUT_4', 4, 1),
                ('2G_LUT_5', 4, 1),
                ('2G_LUT_6', 4, 1),
                ('2G_LUT_7', 4, 1),
                ('5G_LUT_0', 4, 1),
                ('5G_LUT_1', 4, 1),
                ('5G_LUT_2', 4, 1),
                ('5G_LUT_3', 4, 1),
                ('5G_LUT_4', 4, 1),
                ('5G_LUT_5', 4, 1),
                ('5G_LUT_6', 4, 1),
                ('5G_LUT_7', 4, 1),
                ('2G_Channel_Chain0', 14, 1),
                ('2G_Channel_Chain1', 14, 1),
                ('5G_Channel_Chain0', 25, 1),
                ('5G_Channel_Chain1', 25, 1),
                (None, 2, 1),
                ('11b_Power', 4, 1),
                ('11g_Power', 8, 1),
                ('11a_Power', 8, 1),
                ('11n_2G_Power', 17, 1),
                ('11n_5G_Power', 17, 1),
                ('11ac_Power', 20, 1),
                (None, 3, 1),
                ('Green_WIFI_offset', 1, 1),
                ('HT40_2G_Power_offset', 1, 1),
                ('HT40_5G_Power_offset', 1, 1),
                ('VHT40_Power_offset', 1, 1),
                ('VHT80_Power_offset', 1, 1),
                ('SAR_Power_offset', 1, 1),
                ('Mean_Power_offset', 1, 1),
                ('APC_mode', 1, 1),
                ('MAGIC_word', 1, 1),
                (None, 2, 1),
                ('reg_domain1', 1, 4),
                ('reg_domain2', 1, 4),
                ('BW20M', 39, 1),
                ('BW40M', 21, 1),
                ('BW80M', 6, 1),
                (None, 2, 1),
                CRC16
            ],
            [
                *((f'Chain{idx}_{chan}', 16, 1) for chan in WIFI_CHANNELS for idx in range(2)),
                ('DFS_switch', 1, 1),
                ('power_save_switch', 1, 1),
                ('rssi_report_diff', 1, 1),
                ('Ex_FEM_En', 1, 1),
                ('TX_En_Ctrl', 1, 1),
                ('LNA_En_Ctrl', 1, 1),
                ('SW_En_Ctrl', 1, 1),
                ('LNA_Gain', 1, 1),
                ('LNA_Bypass_Gain', 1, 1),
                ('Ex_FEM_PDET', 1, 1),
                (None, 2, 1),
                ('address', 16, 4),
                ('value', 16, 4),
                ('bt_performance_cfg0', 1, 4),
                ('bt_performance_cfg1', 1, 4),
                ('wifi_performance_cfg0', 1, 4),
                ('wifi_performance_cfg2', 1, 4),
                ('strategy_cfg0', 1, 4),
                ('strategy_cfg1', 1, 4),
                ('strategy_cfg2', 1, 4),
                ('compatibility_cfg0', 1, 4),
                ('compatibility_cfg1', 1, 4),
                ('ant_cfg0', 1, 4),
                ('ant_cfg1', 1, 4),
                ('isolation_cfg0', 1, 4),
                ('isolation_cfg1', 1, 4),
                ('reserved_cfg0', 1, 4),
                ('reserved_cfg1', 1, 4),
                ('reserved_cfg2', 1, 4),
                ('reserved_cfg3', 1, 4),
                ('reserved_cfg4', 1, 4),
                ('reserved_cfg5', 1, 4),
                ('reserved_cfg6', 1, 4),
                ('reserved_cfg7', 1, 4),
                CRC16
            ],
            [('rf_config', None, 1), CRC16],
            [
                ('roaming_trigger', 1, 1, 'optional'),
                ('roaming_delta', 1, 1, 'optional'),
                ('roaming_5g_prefer', 1, 1, 'optional'),
                CRC16
            ],
            [('oui_config', None, 4, 'optional'), CRC16],
            [('ap_config', None, 1, 'optional'), CRC16],
        ],
    }
}

if len(sys.argv) != 5 or sys.argv[1] not in FIELDS or sys.argv[2] not in FIELDS[sys.argv[1]]:
    possible_versions = ', '.join(list(FIELDS))
    sys.stderr.write(f'''Usage: {sys.argv[0]} <chipset> <mode> <input_file> <output_file>
Where:
  <chipset> is one of: {possible_versions}
  <mode> is one of: bt_config_rf, bt_config_pskey, wifi_board_config
''')
    sys.exit(1)

config = {}

with open(sys.argv[3], 'r') as f:
    buf = ''
    for line in f:
        if line.isspace():
            continue
        if line.startswith('#') or line.startswith('['):
            continue
        buf += line.strip()
        if buf.endswith(','):
            continue
        key, val = buf.split('=')
        key = key.strip()
        val = [int(x.strip(), base=0) for x in val.split(',')]
        config[key] = val
        buf = ''
    if len(buf) != 0:
        raise EOFError()

def build(fields):
    output_buf = b''

    for field_desc in fields:
        if type(field_desc).__name__ == 'function':
            output_buf += field_desc(output_buf)
            continue

        if isinstance(field_desc, list):
            sub_struct = build(field_desc)
            output_buf += b'SC'
            output_buf += len(sub_struct).to_bytes(2, 'little')
            print('Section size', len(sub_struct))
            output_buf += sub_struct
            continue

        name, num_items, item_size, *optional = field_desc
        try:
            if name is None:
                # padding bytes
                val = [0] * num_items
            else:
                val = config[name]

            if (num_items is not None) and (len(val) != num_items):
                sys.stderr.write(f'Field {name} has wrong length. Consider adapting the script\n')
                sys.exit(1)

            for item in val:
                item &= ((1 << (item_size * 8)) - 1)
                output_buf += item.to_bytes(item_size, 'little')
        except KeyError:
            if len(optional) and optional[0] == 'optional':
                if num_items is not None:
                    output_buf += bytes(item_size * num_items)
            else:
                sys.stderr.write(f'Missing field {name} in config file. Consider adapting the script\n')
                sys.exit(1)

    return output_buf

with open(sys.argv[4], 'wb') as outf:
    outf.write(build(FIELDS[sys.argv[1]][sys.argv[2]]))
