//go:build !linux

package syslogreceiver

import (
	"context"
	"errors"
	"net"
)

// Fora do Linux o receptor serve para desenvolver: um socket, sem contador do kernel.
func listenUDP(ctx context.Context, endpoint string, reusePort bool) (*net.UDPConn, error) {
	if reusePort {
		return nil, errors.New("udp.sockets > 1 só existe no Linux")
	}
	conn, err := (&net.ListenConfig{}).ListenPacket(ctx, "udp", endpoint)
	if err != nil {
		return nil, err
	}
	return conn.(*net.UDPConn), nil
}

func setReceiveBuffer(conn *net.UDPConn, bytes int) (int, error) {
	return bytes, conn.SetReadBuffer(bytes)
}

func kernelDrops(*net.UDPConn) (uint32, error) { return 0, errors.ErrUnsupported }
