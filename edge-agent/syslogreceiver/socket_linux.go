package syslogreceiver

import (
	"context"
	"net"
	"syscall"
	"unsafe"

	"golang.org/x/sys/unix"
)

func listenUDP(ctx context.Context, endpoint string, reusePort bool) (*net.UDPConn, error) {
	lc := net.ListenConfig{Control: func(_, _ string, c syscall.RawConn) (err error) {
		if !reusePort {
			return nil
		}
		cerr := c.Control(func(fd uintptr) {
			err = unix.SetsockoptInt(int(fd), unix.SOL_SOCKET, unix.SO_REUSEPORT, 1)
		})
		if cerr != nil {
			return cerr
		}
		return err
	}}
	conn, err := lc.ListenPacket(ctx, "udp", endpoint)
	if err != nil {
		return nil, err
	}
	return conn.(*net.UDPConn), nil
}

// setReceiveBuffer devolve o tamanho efetivo. SO_RCVBUFFORCE ignora rmem_max, mas
// só com CAP_NET_ADMIN; sem ela cai no SO_RCVBUF comum.
func setReceiveBuffer(conn *net.UDPConn, bytes int) (got int, err error) {
	raw, err := conn.SyscallConn()
	if err != nil {
		return 0, err
	}
	cerr := raw.Control(func(fd uintptr) {
		if unix.SetsockoptInt(int(fd), unix.SOL_SOCKET, unix.SO_RCVBUFFORCE, bytes) != nil {
			if err = unix.SetsockoptInt(int(fd), unix.SOL_SOCKET, unix.SO_RCVBUF, bytes); err != nil {
				return
			}
		}
		got, err = unix.GetsockoptInt(int(fd), unix.SOL_SOCKET, unix.SO_RCVBUF)
	})
	if cerr != nil {
		return 0, cerr
	}
	// O kernel dobra o valor pedido para cobrir a contabilidade dele (socket(7)).
	return got / 2, err
}

// kernelDrops lê o contador do próprio socket (SO_MEMINFO, Linux 4.12+), sem
// procurar a linha certa em /proc/net/udp.
func kernelDrops(conn *net.UDPConn) (drops uint32, err error) {
	raw, err := conn.SyscallConn()
	if err != nil {
		return 0, err
	}
	var info [unix.SK_MEMINFO_VARS]uint32
	size := uint32(unsafe.Sizeof(info))
	cerr := raw.Control(func(fd uintptr) {
		_, _, errno := unix.Syscall6(unix.SYS_GETSOCKOPT, fd, unix.SOL_SOCKET, unix.SO_MEMINFO,
			uintptr(unsafe.Pointer(&info)), uintptr(unsafe.Pointer(&size)), 0)
		if errno != 0 {
			err = errno
		}
	})
	if cerr != nil {
		return 0, cerr
	}
	return info[unix.SK_MEMINFO_DROPS], err
}
