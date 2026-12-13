#!/usr/bin/env python3
"""Regenerates bpsk_duplex_node.grc (GNU Radio 3.10 YAML) from the embedded-block sources in epy/.

The committed bpsk_duplex_node.grc is the deliverable; this script only exists so the
embedded Python blocks and the flowgraph stay in sync.  Usage:  python3 build_grc.py
"""
import os
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))


def src(name):
    with open(os.path.join(HERE, 'epy', name)) as f:
        return f.read()


def block(name, bid, params, xy, state='true'):
    return {'name': name, 'id': bid, 'parameters': params,
            'states': {'coordinate': list(xy), 'rotation': 0, 'state': state}}


def param(name, label, value, typ, short, xy):
    return block(name, 'parameter', {'label': label, 'type': typ, 'value': value,
                                     'short_id': short, 'hide': 'none'}, xy)


def var(name, value, xy):
    return block(name, 'variable', {'value': value}, xy)


def build(verify=False):
    b = []
    b.append({'options': {'parameters': {
        'author': 'Wattever', 'category': 'Custom', 'cmake_opt': '', 'comment': '',
        'copyright': '', 'description': 'Wattever duplex BPSK node: PlutoSDR Sink (TX) + PlutoSDR Source (RX)',
        'gen_cmake': 'On', 'gen_linking': 'dynamic', 'generate_options': 'no_gui',
        'hier_block_src_path': '.:', 'id': 'bpsk_duplex_node', 'max_nouts': '0',
        'output_language': 'python', 'placement': '(0,0)', 'qt_qss_theme': '',
        'realtime_scheduling': '', 'run': 'True', 'run_command': '{python} -u {filename}',
        'run_options': 'run', 'sizing_mode': 'fixed', 'thread_safe_setters': '',
        'title': 'BPSK Duplex Node', 'window_size': '(1000,1000)'},
        'states': {'coordinate': [8, 8], 'rotation': 0, 'state': 'enabled'}}})

    # ---- command-line parameters (filled from config/node_*.json by src/modem.py)
    P = [
        ('pluto_uri', 'Pluto URI', "'ip:192.168.1.10'", 'str', 'u'),
        ('tx_freq', 'TX Frequency Hz', '1395000000', 'eng_float', 't'),
        ('rx_freq', 'RX Frequency Hz', '1396200000', 'eng_float', 'r'),
        ('samp_rate', 'Sample Rate Hz', '1000000', 'intx', 's'),
        ('symbol_rate', 'Symbol Rate Bd', '50000', 'intx', 'y'),
        ('rf_bw', 'RF Bandwidth Hz', '400000', 'intx', 'b'),
        ('tx_atten', 'TX Attenuation dB', '30.0', 'eng_float', 'a'),
        ('rx_gain', 'RX Gain dB', '40.0', 'eng_float', 'g'),
        ('rrc_alpha', 'RRC Roll-off', '0.35', 'eng_float', 'l'),
        ('tx_amp', 'TX Digital Amplitude', '0.7', 'eng_float', 'm'),
        ('tx_port', 'ZMQ TX Port', '5555', 'intx', 'p'),
        ('rx_port', 'ZMQ RX Port', '5556', 'intx', 'q'),
        ('max_payload', 'Max Payload Bytes', '96', 'intx', 'x'),
        ('buf_size', 'Pluto Buffer Samples', '8192', 'intx', 'z'),
        ('max_cfo', 'Max Carrier Offset Hz', '40000', 'eng_float', 'c'),
    ]
    if verify:   # software channel endpoints (used only to verify the DSP chain off-hardware)
        P += [('iq_tx_port', 'IQ TX Port', '6001', 'intx', 'i'),
              ('iq_rx_port', 'IQ RX Port', '6002', 'intx', 'j')]
    for i, (n, lab, val, typ, sid) in enumerate(P):
        b.append(param(n, lab, val, typ, sid, (8 + 190 * (i % 7), 70 + 70 * (i // 7))))

    # ---- derived variables
    b.append(var('sps', 'int(samp_rate / symbol_rate)', (8, 230)))
    b.append(block('tx_rrc_taps', 'variable_rrc_filter_taps',
                   {'alpha': 'rrc_alpha', 'gain': 'sps', 'ntaps': '11*sps+1', 'samp_rate': 'samp_rate',
                    'sym_rate': 'symbol_rate', 'value': ''}, (200, 230)))
    b.append(block('rx_rrc_taps', 'variable_rrc_filter_taps',
                   {'alpha': 'rrc_alpha', 'gain': '1.0', 'ntaps': '11*sps+1', 'samp_rate': 'samp_rate',
                    'sym_rate': 'symbol_rate', 'value': ''}, (400, 230)))
    b.append(block('rx_lpf_taps', 'variable_low_pass_filter_taps',
                   {'beta': '6.76', 'cutoff_freq': '0.5*symbol_rate*(1+rrc_alpha)+max_cfo+5000', 'gain': '1.0',
                    'samp_rate': 'samp_rate', 'width': '60000', 'win': 'window.WIN_HAMMING', 'value': ''},
                   (600, 230)))

    # ---- TX chain:  ZMQ -> burst source (bits -> BPSK symbols) -> RRC -> amplitude -> PlutoSDR Sink
    b.append(block('zmq_tx_in', 'zeromq_pull_msg_source',
                   {'address': "'tcp://127.0.0.1:%d' % tx_port", 'bind': 'True', 'timeout': '100'}, (8, 330)))
    # tx_burst maps bits -> BPSK symbols itself (no separate Chunks-to-Symbols block) and keeps a small
    # output buffer: it fills idle symbols forever, so its buffer is always full and is pure TX latency.
    b.append(block('tx_burst', 'epy_block',
                   {'_source_code': src('epy_tx_burst.py'), 'guard_bits': '32', 'maxoutbuf': '512',
                    'minoutbuf': '0'}, (260, 330)))
    b.append(block('tx_rrc', 'interp_fir_filter_xxx',
                   {'type': 'ccf', 'interp': 'sps', 'taps': 'tx_rrc_taps', 'samp_delay': '0'}, (760, 340)))
    b.append(block('tx_scale', 'blocks_multiply_const_vxx',
                   {'type': 'complex', 'const': 'tx_amp', 'vlen': '1'}, (980, 340)))

    # ---- RX chain
    b.append(block('rx_lpf', 'fir_filter_xxx',
                   {'type': 'ccf', 'decim': '1', 'taps': 'rx_lpf_taps', 'samp_delay': '0'}, (260, 500)))
    b.append(block('rx_cfo', 'epy_block',
                   {'_source_code': src('epy_cfo.py'), 'samp_rate': 'samp_rate', 'max_cfo': 'max_cfo',
                    'fft_size': '4096', 'hop': '1024', 'thresh_db': '18.0', 'smooth': '0.6',
                    'maxoutbuf': '0', 'minoutbuf': '0'}, (480, 500)))
    b.append(block('rx_agc', 'analog_agc2_xx',
                   {'type': 'complex', 'attack_rate': '5e-2', 'decay_rate': '5e-4', 'reference': '1.0',
                    'gain': '1.0', 'max_gain': '65536'}, (720, 500)))
    b.append(block('rx_matched', 'fir_filter_xxx',
                   {'type': 'ccf', 'decim': '1', 'taps': 'rx_rrc_taps', 'samp_delay': '0'}, (940, 500)))
    b.append(block('rx_timing', 'digital_symbol_sync_xx',
                   {'type': 'cc', 'ted_type': 'digital.TED_MUELLER_AND_MULLER',
                    'constellation': 'digital.constellation_bpsk().base()', 'sps': 'sps', 'ted_gain': '1.0',
                    'loop_bw': '0.03', 'damping': '1.0', 'max_dev': '1.5', 'osps': '1',
                    'resamp_type': 'digital.IR_MMSE_8TAP', 'nfilters': '128', 'pfb_mf_taps': '[]'},
                   (8, 620)))
    b.append(block('rx_costas', 'digital_costas_loop_cc',
                   {'w': '0.05', 'order': '2', 'use_snr': 'False'}, (280, 620)))
    b.append(block('rx_real', 'blocks_complex_to_real', {'vlen': '1'}, (500, 620)))
    b.append(block('rx_slicer', 'digital_binary_slicer_fb', {}, (680, 620)))
    b.append(block('rx_frame_sync', 'epy_block',
                   {'_source_code': src('epy_frame_sync.py'), 'tolerance': '4',
                    'max_payload': 'max_payload', 'maxoutbuf': '0', 'minoutbuf': '0'}, (880, 620)))
    b.append(block('zmq_rx_out', 'zeromq_push_msg_sink',
                   {'address': "'tcp://127.0.0.1:%d' % rx_port", 'bind': 'True', 'timeout': '100'},
                   (1120, 640)))

    conn = [
        ['zmq_tx_in', 'out', 'tx_burst', 'pdu'],
        ['tx_burst', '0', 'tx_rrc', '0'],
        ['tx_rrc', '0', 'tx_scale', '0'],
        ['rx_lpf', '0', 'rx_cfo', '0'],
        ['rx_cfo', '0', 'rx_agc', '0'],
        ['rx_agc', '0', 'rx_matched', '0'],
        ['rx_matched', '0', 'rx_timing', '0'],
        ['rx_timing', '0', 'rx_costas', '0'],
        ['rx_costas', '0', 'rx_real', '0'],
        ['rx_costas', '0', 'rx_frame_sync', '0'],
        ['rx_real', '0', 'rx_slicer', '0'],
        ['rx_slicer', '0', 'rx_frame_sync', '1'],
        ['rx_frame_sync', 'frames', 'zmq_rx_out', 'in'],
    ]

    if not verify:
        # ---- the real SDR interface: PlutoSDR Sink / PlutoSDR Source (gr-iio)
        b.append(block('pluto_sink', 'iio_pluto_sink',
                       {'type': 'fc32', 'uri': 'pluto_uri', 'frequency': 'int(tx_freq)',
                        'samplerate': 'samp_rate', 'bandwidth': 'rf_bw', 'buffer_size': 'buf_size',
                        'cyclic': 'False', 'attenuation1': 'tx_atten', 'len_tag_key': '""',
                        'filter_source': "'Auto'", 'filter': '', 'fpass': '0', 'fstop': '0'}, (1200, 340)))
        b.append(block('pluto_source', 'iio_pluto_source',
                       {'type': 'fc32', 'uri': 'pluto_uri', 'frequency': 'int(rx_freq)',
                        'samplerate': 'samp_rate', 'bandwidth': 'rf_bw', 'buffer_size': 'buf_size',
                        'quadrature': 'True', 'rfdc': 'True', 'bbdc': 'True', 'gain1': "'manual'",
                        'manual_gain1': 'rx_gain', 'len_tag_key': '""', 'filter_source': "'Auto'",
                        'filter': '', 'fpass': '0', 'fstop': '0'}, (8, 500)))
        conn += [['tx_scale', '0', 'pluto_sink', '0'], ['pluto_source', '0', 'rx_lpf', '0']]
    else:
        b.append(block('v_throttle', 'blocks_throttle',
                       {'type': 'complex', 'samples_per_second': 'samp_rate', 'vlen': '1', 'ignoretag': 'True'},
                       (1200, 340)))
        b.append(block('v_iq_out', 'zeromq_push_sink',
                       {'type': 'complex', 'vlen': '1', 'address': "'tcp://127.0.0.1:%d' % iq_tx_port",
                        'timeout': '100', 'pass_tags': 'False', 'hwm': '-1', 'bind': 'True'}, (1400, 340)))
        b.append(block('v_iq_in', 'zeromq_pull_source',
                       {'type': 'complex', 'vlen': '1', 'address': "'tcp://127.0.0.1:%d' % iq_rx_port",
                        'timeout': '100', 'pass_tags': 'False', 'hwm': '-1', 'bind': 'False'}, (8, 500)))
        conn += [['tx_scale', '0', 'v_throttle', '0'], ['v_throttle', '0', 'v_iq_out', '0'],
                 ['v_iq_in', '0', 'rx_lpf', '0']]

    doc = {'options': b[0]['options'] if 'options' in b[0] else None}
    top = b[0]
    blocks = b[1:]
    return {'options': top['options'], 'blocks': blocks, 'connections': conn,
            'metadata': {'file_format': 1, 'grc_version': '3.10.9.2'}}


def dump(doc, path):
    class D(yaml.SafeDumper):
        pass

    def strrep(dumper, data):
        if '\n' in data:
            return dumper.represent_scalar('tag:yaml.org,2002:str', data, style='|')
        return dumper.represent_scalar('tag:yaml.org,2002:str', data)
    D.add_representer(str, strrep)
    with open(path, 'w') as f:
        yaml.dump(doc, f, Dumper=D, sort_keys=False, default_flow_style=False, width=200)


if __name__ == '__main__':
    dump(build(False), os.path.join(HERE, 'bpsk_duplex_node.grc'))
    print('wrote bpsk_duplex_node.grc')
    if '--verify' in sys.argv:
        dump(build(True), sys.argv[sys.argv.index('--verify') + 1])
        print('wrote verification variant')
