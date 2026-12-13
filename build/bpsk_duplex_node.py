#!/usr/bin/env python3
# -*- coding: utf-8 -*-

#
# SPDX-License-Identifier: GPL-3.0
#
# GNU Radio Python Flow Graph
# Title: BPSK Duplex Node
# Author: Wattever
# Description: Wattever duplex BPSK node: PlutoSDR Sink (TX) + PlutoSDR Source (RX)
# GNU Radio version: 3.10.12.0

from gnuradio import analog
from gnuradio import blocks
from gnuradio import digital
from gnuradio import filter
from gnuradio.filter import firdes
from gnuradio import iio
from gnuradio import zeromq
import bpsk_duplex_node_rx_cfo as rx_cfo  # embedded python block
import bpsk_duplex_node_rx_frame_sync as rx_frame_sync  # embedded python block
import bpsk_duplex_node_tx_burst as tx_burst  # embedded python block
import threading
from gnuradio import gr
from gnuradio.filter import firdes
from gnuradio.fft import window
import sys
import signal
from argparse import ArgumentParser
from gnuradio.eng_arg import eng_float, intx
from gnuradio import eng_notation




class bpsk_duplex_node(gr.top_block):

    def __init__(self, buf_size=8192, max_cfo=40000, max_payload=96, pluto_uri='ip:192.168.1.10', rf_bw=400000, rrc_alpha=0.35, rx_freq=1396200000, rx_gain=40.0, rx_port=5556, samp_rate=1000000, symbol_rate=50000, tx_amp=0.7, tx_atten=30.0, tx_freq=1395000000, tx_port=5555):
        gr.top_block.__init__(self, "BPSK Duplex Node", catch_exceptions=True)

        ##################################################
        # Parameters
        ##################################################
        self.buf_size = buf_size
        self.max_cfo = max_cfo
        self.max_payload = max_payload
        self.pluto_uri = pluto_uri
        self.rf_bw = rf_bw
        self.rrc_alpha = rrc_alpha
        self.rx_freq = rx_freq
        self.rx_gain = rx_gain
        self.rx_port = rx_port
        self.samp_rate = samp_rate
        self.symbol_rate = symbol_rate
        self.tx_amp = tx_amp
        self.tx_atten = tx_atten
        self.tx_freq = tx_freq
        self.tx_port = tx_port

        ##################################################
        # Variables
        ##################################################
        self.sps = sps = int(samp_rate / symbol_rate)
        self.tx_rrc_taps = tx_rrc_taps = firdes.root_raised_cosine(sps, samp_rate,symbol_rate, rrc_alpha, (11*sps+1))
        self.rx_rrc_taps = rx_rrc_taps = firdes.root_raised_cosine(1.0, samp_rate,symbol_rate, rrc_alpha, (11*sps+1))
        self.rx_lpf_taps = rx_lpf_taps = firdes.low_pass(1.0, samp_rate, 0.5*symbol_rate*(1+rrc_alpha)+max_cfo+5000, 60000, window.WIN_HAMMING, 6.76)

        ##################################################
        # Blocks
        ##################################################

        self.zmq_tx_in = zeromq.pull_msg_source('tcp://127.0.0.1:%d' % tx_port, 100, True)
        self.zmq_rx_out = zeromq.push_msg_sink('tcp://127.0.0.1:%d' % rx_port, 100, True)
        self.tx_scale = blocks.multiply_const_cc(tx_amp)
        self.tx_rrc = filter.interp_fir_filter_ccf(sps, tx_rrc_taps)
        self.tx_rrc.declare_sample_delay(0)
        self.tx_burst = tx_burst.blk(guard_bits=32)
        self.tx_burst.set_max_output_buffer(512)
        self.rx_timing = digital.symbol_sync_cc(
            digital.TED_MUELLER_AND_MULLER,
            sps,
            0.03,
            1.0,
            1.0,
            1.5,
            1,
            digital.constellation_bpsk().base(),
            digital.IR_MMSE_8TAP,
            128,
            [])
        self.rx_slicer = digital.binary_slicer_fb()
        self.rx_real = blocks.complex_to_real(1)
        self.rx_matched = filter.fir_filter_ccf(1, rx_rrc_taps)
        self.rx_matched.declare_sample_delay(0)
        self.rx_lpf = filter.fir_filter_ccf(1, rx_lpf_taps)
        self.rx_lpf.declare_sample_delay(0)
        self.rx_frame_sync = rx_frame_sync.blk(tolerance=4, max_payload=max_payload)
        self.rx_costas = digital.costas_loop_cc(0.05, 2, False)
        self.rx_cfo = rx_cfo.blk(samp_rate=samp_rate, max_cfo=max_cfo, fft_size=4096, hop=1024, thresh_db=18.0, smooth=0.6)
        self.rx_agc = analog.agc2_cc((5e-2), (5e-4), 1.0, 1.0, 65536)
        self.pluto_source = iio.fmcomms2_source_fc32(pluto_uri if pluto_uri else iio.get_pluto_uri(), [True, True], buf_size)
        self.pluto_source.set_len_tag_key("")
        self.pluto_source.set_frequency(int(rx_freq))
        self.pluto_source.set_samplerate(samp_rate)
        self.pluto_source.set_gain_mode(0, 'manual')
        self.pluto_source.set_gain(0, rx_gain)
        self.pluto_source.set_quadrature(True)
        self.pluto_source.set_rfdc(True)
        self.pluto_source.set_bbdc(True)
        self.pluto_source.set_filter_params('Auto', '', 0, 0)
        self.pluto_sink = iio.fmcomms2_sink_fc32(pluto_uri if pluto_uri else iio.get_pluto_uri(), [True, True], buf_size, False)
        self.pluto_sink.set_len_tag_key("")
        self.pluto_sink.set_bandwidth(rf_bw)
        self.pluto_sink.set_frequency(int(tx_freq))
        self.pluto_sink.set_samplerate(samp_rate)
        self.pluto_sink.set_attenuation(0, tx_atten)
        self.pluto_sink.set_filter_params('Auto', '', 0, 0)


        ##################################################
        # Connections
        ##################################################
        self.msg_connect((self.rx_frame_sync, 'frames'), (self.zmq_rx_out, 'in'))
        self.msg_connect((self.zmq_tx_in, 'out'), (self.tx_burst, 'pdu'))
        self.connect((self.pluto_source, 0), (self.rx_lpf, 0))
        self.connect((self.rx_agc, 0), (self.rx_matched, 0))
        self.connect((self.rx_cfo, 0), (self.rx_agc, 0))
        self.connect((self.rx_costas, 0), (self.rx_frame_sync, 0))
        self.connect((self.rx_costas, 0), (self.rx_real, 0))
        self.connect((self.rx_lpf, 0), (self.rx_cfo, 0))
        self.connect((self.rx_matched, 0), (self.rx_timing, 0))
        self.connect((self.rx_real, 0), (self.rx_slicer, 0))
        self.connect((self.rx_slicer, 0), (self.rx_frame_sync, 1))
        self.connect((self.rx_timing, 0), (self.rx_costas, 0))
        self.connect((self.tx_burst, 0), (self.tx_rrc, 0))
        self.connect((self.tx_rrc, 0), (self.tx_scale, 0))
        self.connect((self.tx_scale, 0), (self.pluto_sink, 0))


    def get_buf_size(self):
        return self.buf_size

    def set_buf_size(self, buf_size):
        self.buf_size = buf_size

    def get_max_cfo(self):
        return self.max_cfo

    def set_max_cfo(self, max_cfo):
        self.max_cfo = max_cfo
        self.set_rx_lpf_taps(firdes.low_pass(1.0, self.samp_rate, 0.5*self.symbol_rate*(1+self.rrc_alpha)+self.max_cfo+5000, 60000, window.WIN_HAMMING, 6.76))

    def get_max_payload(self):
        return self.max_payload

    def set_max_payload(self, max_payload):
        self.max_payload = max_payload
        self.rx_frame_sync.max_payload = self.max_payload

    def get_pluto_uri(self):
        return self.pluto_uri

    def set_pluto_uri(self, pluto_uri):
        self.pluto_uri = pluto_uri

    def get_rf_bw(self):
        return self.rf_bw

    def set_rf_bw(self, rf_bw):
        self.rf_bw = rf_bw
        self.pluto_sink.set_bandwidth(self.rf_bw)

    def get_rrc_alpha(self):
        return self.rrc_alpha

    def set_rrc_alpha(self, rrc_alpha):
        self.rrc_alpha = rrc_alpha
        self.set_rx_lpf_taps(firdes.low_pass(1.0, self.samp_rate, 0.5*self.symbol_rate*(1+self.rrc_alpha)+self.max_cfo+5000, 60000, window.WIN_HAMMING, 6.76))
        self.set_rx_rrc_taps(firdes.root_raised_cosine(1.0, self.samp_rate, self.symbol_rate, self.rrc_alpha, (11*self.sps+1)))
        self.set_tx_rrc_taps(firdes.root_raised_cosine(self.sps, self.samp_rate, self.symbol_rate, self.rrc_alpha, (11*self.sps+1)))

    def get_rx_freq(self):
        return self.rx_freq

    def set_rx_freq(self, rx_freq):
        self.rx_freq = rx_freq
        self.pluto_source.set_frequency(int(self.rx_freq))

    def get_rx_gain(self):
        return self.rx_gain

    def set_rx_gain(self, rx_gain):
        self.rx_gain = rx_gain
        self.pluto_source.set_gain(0, self.rx_gain)

    def get_rx_port(self):
        return self.rx_port

    def set_rx_port(self, rx_port):
        self.rx_port = rx_port

    def get_samp_rate(self):
        return self.samp_rate

    def set_samp_rate(self, samp_rate):
        self.samp_rate = samp_rate
        self.set_rx_lpf_taps(firdes.low_pass(1.0, self.samp_rate, 0.5*self.symbol_rate*(1+self.rrc_alpha)+self.max_cfo+5000, 60000, window.WIN_HAMMING, 6.76))
        self.set_rx_rrc_taps(firdes.root_raised_cosine(1.0, self.samp_rate, self.symbol_rate, self.rrc_alpha, (11*self.sps+1)))
        self.set_sps(int(self.samp_rate / self.symbol_rate))
        self.set_tx_rrc_taps(firdes.root_raised_cosine(self.sps, self.samp_rate, self.symbol_rate, self.rrc_alpha, (11*self.sps+1)))
        self.pluto_sink.set_samplerate(self.samp_rate)
        self.pluto_source.set_samplerate(self.samp_rate)

    def get_symbol_rate(self):
        return self.symbol_rate

    def set_symbol_rate(self, symbol_rate):
        self.symbol_rate = symbol_rate
        self.set_rx_lpf_taps(firdes.low_pass(1.0, self.samp_rate, 0.5*self.symbol_rate*(1+self.rrc_alpha)+self.max_cfo+5000, 60000, window.WIN_HAMMING, 6.76))
        self.set_rx_rrc_taps(firdes.root_raised_cosine(1.0, self.samp_rate, self.symbol_rate, self.rrc_alpha, (11*self.sps+1)))
        self.set_sps(int(self.samp_rate / self.symbol_rate))
        self.set_tx_rrc_taps(firdes.root_raised_cosine(self.sps, self.samp_rate, self.symbol_rate, self.rrc_alpha, (11*self.sps+1)))

    def get_tx_amp(self):
        return self.tx_amp

    def set_tx_amp(self, tx_amp):
        self.tx_amp = tx_amp
        self.tx_scale.set_k(self.tx_amp)

    def get_tx_atten(self):
        return self.tx_atten

    def set_tx_atten(self, tx_atten):
        self.tx_atten = tx_atten
        self.pluto_sink.set_attenuation(0,self.tx_atten)

    def get_tx_freq(self):
        return self.tx_freq

    def set_tx_freq(self, tx_freq):
        self.tx_freq = tx_freq
        self.pluto_sink.set_frequency(int(self.tx_freq))

    def get_tx_port(self):
        return self.tx_port

    def set_tx_port(self, tx_port):
        self.tx_port = tx_port

    def get_sps(self):
        return self.sps

    def set_sps(self, sps):
        self.sps = sps
        self.set_rx_rrc_taps(firdes.root_raised_cosine(1.0, self.samp_rate, self.symbol_rate, self.rrc_alpha, (11*self.sps+1)))
        self.set_tx_rrc_taps(firdes.root_raised_cosine(self.sps, self.samp_rate, self.symbol_rate, self.rrc_alpha, (11*self.sps+1)))
        self.rx_timing.set_sps(self.sps)

    def get_tx_rrc_taps(self):
        return self.tx_rrc_taps

    def set_tx_rrc_taps(self, tx_rrc_taps):
        self.tx_rrc_taps = tx_rrc_taps
        self.tx_rrc.set_taps(self.tx_rrc_taps)

    def get_rx_rrc_taps(self):
        return self.rx_rrc_taps

    def set_rx_rrc_taps(self, rx_rrc_taps):
        self.rx_rrc_taps = rx_rrc_taps
        self.rx_matched.set_taps(self.rx_rrc_taps)

    def get_rx_lpf_taps(self):
        return self.rx_lpf_taps

    def set_rx_lpf_taps(self, rx_lpf_taps):
        self.rx_lpf_taps = rx_lpf_taps
        self.rx_lpf.set_taps(self.rx_lpf_taps)



def argument_parser():
    description = 'Wattever duplex BPSK node: PlutoSDR Sink (TX) + PlutoSDR Source (RX)'
    parser = ArgumentParser(description=description)
    parser.add_argument(
        "-z", "--buf-size", dest="buf_size", type=intx, default=8192,
        help="Set Pluto Buffer Samples [default=%(default)r]")
    parser.add_argument(
        "-c", "--max-cfo", dest="max_cfo", type=eng_float, default=eng_notation.num_to_str(float(40000)),
        help="Set Max Carrier Offset Hz [default=%(default)r]")
    parser.add_argument(
        "-x", "--max-payload", dest="max_payload", type=intx, default=96,
        help="Set Max Payload Bytes [default=%(default)r]")
    parser.add_argument(
        "-u", "--pluto-uri", dest="pluto_uri", type=str, default='ip:192.168.1.10',
        help="Set Pluto URI [default=%(default)r]")
    parser.add_argument(
        "-b", "--rf-bw", dest="rf_bw", type=intx, default=400000,
        help="Set RF Bandwidth Hz [default=%(default)r]")
    parser.add_argument(
        "-l", "--rrc-alpha", dest="rrc_alpha", type=eng_float, default=eng_notation.num_to_str(float(0.35)),
        help="Set RRC Roll-off [default=%(default)r]")
    parser.add_argument(
        "-r", "--rx-freq", dest="rx_freq", type=eng_float, default=eng_notation.num_to_str(float(1396200000)),
        help="Set RX Frequency Hz [default=%(default)r]")
    parser.add_argument(
        "-g", "--rx-gain", dest="rx_gain", type=eng_float, default=eng_notation.num_to_str(float(40.0)),
        help="Set RX Gain dB [default=%(default)r]")
    parser.add_argument(
        "-q", "--rx-port", dest="rx_port", type=intx, default=5556,
        help="Set ZMQ RX Port [default=%(default)r]")
    parser.add_argument(
        "-s", "--samp-rate", dest="samp_rate", type=intx, default=1000000,
        help="Set Sample Rate Hz [default=%(default)r]")
    parser.add_argument(
        "-y", "--symbol-rate", dest="symbol_rate", type=intx, default=50000,
        help="Set Symbol Rate Bd [default=%(default)r]")
    parser.add_argument(
        "-m", "--tx-amp", dest="tx_amp", type=eng_float, default=eng_notation.num_to_str(float(0.7)),
        help="Set TX Digital Amplitude [default=%(default)r]")
    parser.add_argument(
        "-a", "--tx-atten", dest="tx_atten", type=eng_float, default=eng_notation.num_to_str(float(30.0)),
        help="Set TX Attenuation dB [default=%(default)r]")
    parser.add_argument(
        "-t", "--tx-freq", dest="tx_freq", type=eng_float, default=eng_notation.num_to_str(float(1395000000)),
        help="Set TX Frequency Hz [default=%(default)r]")
    parser.add_argument(
        "-p", "--tx-port", dest="tx_port", type=intx, default=5555,
        help="Set ZMQ TX Port [default=%(default)r]")
    return parser


def main(top_block_cls=bpsk_duplex_node, options=None):
    if options is None:
        options = argument_parser().parse_args()
    tb = top_block_cls(buf_size=options.buf_size, max_cfo=options.max_cfo, max_payload=options.max_payload, pluto_uri=options.pluto_uri, rf_bw=options.rf_bw, rrc_alpha=options.rrc_alpha, rx_freq=options.rx_freq, rx_gain=options.rx_gain, rx_port=options.rx_port, samp_rate=options.samp_rate, symbol_rate=options.symbol_rate, tx_amp=options.tx_amp, tx_atten=options.tx_atten, tx_freq=options.tx_freq, tx_port=options.tx_port)

    def sig_handler(sig=None, frame=None):
        tb.stop()
        tb.wait()

        sys.exit(0)

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    tb.start()

    tb.wait()


if __name__ == '__main__':
    main()
