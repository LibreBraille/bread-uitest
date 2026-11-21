/* Fast onKeyEvent sweeper: one process, sends press+release for a code range,
 * timestamping each to stderr so a braille-file watcher can correlate a flip. */
#include <dbus/dbus.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
#include <sys/time.h>
static double now(){struct timeval t;gettimeofday(&t,0);return t.tv_sec+t.tv_usec/1e6;}
static DBusConnection*C;
static void send(unsigned char type,unsigned char st,unsigned char mod,unsigned code,unsigned char src){
  DBusMessage*m=dbus_message_new_method_call("com.humanware.app.terminal","/key_event",
    "hwcommon.key_event","onKeyEvent");
  dbus_bool_t r;
  dbus_message_append_args(m,DBUS_TYPE_BYTE,&type,DBUS_TYPE_BYTE,&st,DBUS_TYPE_BYTE,&mod,
    DBUS_TYPE_UINT32,&code,DBUS_TYPE_BYTE,&src,DBUS_TYPE_INVALID);
  dbus_message_set_no_reply(m,TRUE);
  dbus_connection_send(C,m,0); dbus_connection_flush(C); dbus_message_unref(m);
}
int main(int argc,char**argv){
  int type=atoi(argv[1]), src=atoi(argv[2]), lo=atoi(argv[3]), hi=atoi(argv[4]);
  DBusError e;dbus_error_init(&e); C=dbus_bus_get(DBUS_BUS_SYSTEM,&e);
  if(!C){fprintf(stderr,"connect: %s\n",e.message);return 1;}
  for(int code=lo;code<=hi;code++){
    fprintf(stderr,"@%.3f code=%d type=%d src=%d\n",now(),code,type,src);fflush(stderr);
    send(type,1,0,code,src); usleep(60000); send(type,0,0,code,src); usleep(240000);
  }
  fprintf(stderr,"@%.3f DONE\n",now());fflush(stderr);
  return 0;
}
