/* Replay an exact onKeyEvent sequence. args: src then tuples type:state:code .
 * e.g. injectseq 1 0:1:504 0:1:505 0:0:505 0:0:504 2:255:63616 */
#include <dbus/dbus.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
static DBusConnection*C;
static void ev(unsigned char type,unsigned char st,unsigned code,unsigned char src){
  DBusMessage*m=dbus_message_new_method_call("com.humanware.app.terminal","/key_event",
    "hwcommon.key_event","onKeyEvent"); unsigned char mod=0;
  dbus_message_append_args(m,DBUS_TYPE_BYTE,&type,DBUS_TYPE_BYTE,&st,DBUS_TYPE_BYTE,&mod,
    DBUS_TYPE_UINT32,&code,DBUS_TYPE_BYTE,&src,DBUS_TYPE_INVALID);
  dbus_message_set_no_reply(m,TRUE);
  dbus_connection_send(C,m,0);dbus_connection_flush(C);dbus_message_unref(m);
}
int main(int argc,char**argv){
  unsigned char src=atoi(argv[1]);
  DBusError e;dbus_error_init(&e);C=dbus_bus_get(DBUS_BUS_SYSTEM,&e);
  if(!C){fprintf(stderr,"connect:%s\n",e.message);return 1;}
  for(int i=2;i<argc;i++){ unsigned t,s,c; sscanf(argv[i],"%u:%u:%u",&t,&s,&c);
    ev((unsigned char)t,(unsigned char)s,c,src); usleep(40000); }
  return 0;
}
