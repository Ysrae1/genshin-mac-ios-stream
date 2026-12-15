/* Pure SDK ABI check: no socket, capture or network operation. */
#include <stddef.h>
#include <stdio.h>
#include <sys/socket.h>
#include <netinet/tcp.h>
int main(void) {
    printf("{\"size\":%zu,\"TCP_CONNECTION_INFO\":%d,\"SO_NWRITE\":%d,"
           "\"tcpi_rto\":%zu,\"tcpi_snd_sbbytes\":%zu,\"tcpi_rttcur\":%zu,"
           "\"tcpi_txpackets\":%zu,\"tcpi_txbytes\":%zu,"
           "\"tcpi_txretransmitbytes\":%zu,\"tcpi_rxpackets\":%zu,"
           "\"tcpi_txretransmitpackets\":%zu}\n",
           sizeof(struct tcp_connection_info), TCP_CONNECTION_INFO, SO_NWRITE,
           offsetof(struct tcp_connection_info, tcpi_rto),
           offsetof(struct tcp_connection_info, tcpi_snd_sbbytes),
           offsetof(struct tcp_connection_info, tcpi_rttcur),
           offsetof(struct tcp_connection_info, tcpi_txpackets),
           offsetof(struct tcp_connection_info, tcpi_txbytes),
           offsetof(struct tcp_connection_info, tcpi_txretransmitbytes),
           offsetof(struct tcp_connection_info, tcpi_rxpackets),
           offsetof(struct tcp_connection_info, tcpi_txretransmitpackets));
    return 0;
}
