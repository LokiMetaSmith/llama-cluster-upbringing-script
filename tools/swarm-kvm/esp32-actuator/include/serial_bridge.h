/*
 * Serial bridge stub for UART console passthrough.
 * 
 * Future extension: bridge USB CDC serial to target server's UART header.
 */

#ifndef SERIAL_BRIDGE_H
#define SERIAL_BRIDGE_H

#if ENABLE_SERIAL_BRIDGE

void serial_bridge_init(void);
void serial_bridge_task(void);

#else

// Stubs when disabled
#define serial_bridge_init()
#define serial_bridge_task()

#endif

#endif // SERIAL_BRIDGE_H
