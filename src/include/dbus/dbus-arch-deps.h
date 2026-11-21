/* dbus-arch-deps.h for 32-bit ARM EABI (the firmware target).
 *
 * The libdbus helper tools are compiled against the host's <dbus/dbus.h> (the API is
 * architecture-neutral) and linked with the firmware's own libdbus-1 (1.12 series).
 * The host's copy of this one header describes the host ABI (64-bit long), so this
 * target version is placed first on the include path. */
#if !defined (DBUS_INSIDE_DBUS_H) && !defined (DBUS_COMPILATION)
#error "Only <dbus/dbus.h> can be included directly, this file may disappear or change contents."
#endif
#ifndef DBUS_ARCH_DEPS_H
#define DBUS_ARCH_DEPS_H
#include <dbus/dbus-macros.h>
DBUS_BEGIN_DECLS
#define DBUS_HAVE_INT64 1
_DBUS_GNUC_EXTENSION typedef long long dbus_int64_t;
_DBUS_GNUC_EXTENSION typedef unsigned long long dbus_uint64_t;
#define DBUS_INT64_MODIFIER "ll"
#define DBUS_INT64_CONSTANT(val)  (_DBUS_GNUC_EXTENSION (val##LL))
#define DBUS_UINT64_CONSTANT(val) (_DBUS_GNUC_EXTENSION (val##ULL))
typedef int dbus_int32_t;
typedef unsigned int dbus_uint32_t;
typedef short dbus_int16_t;
typedef unsigned short dbus_uint16_t;
#define DBUS_SIZEOF_VOID_P 4
#define DBUS_MAJOR_VERSION 1
#define DBUS_MINOR_VERSION 12
#define DBUS_MICRO_VERSION 0
#define DBUS_VERSION_STRING "1.12.0"
#define DBUS_VERSION ((1 << 16) | (12 << 8) | (0))
DBUS_END_DECLS
#endif /* DBUS_ARCH_DEPS_H */
