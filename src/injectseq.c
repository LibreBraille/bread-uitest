/* Replay an exact onKeyEvent sequence. args: src then tuples type:state:code .
 * e.g. injectseq 1 0:1:504 0:1:505 0:0:505 0:0:504 2:255:63616
 *
 * injectseq --serve FIFO ACK: stay on the bus and replay one sequence per line written to FIFO,
 * "ID SRC TUPLE...", appending "done ID" to ACK once it is sent, so that a test run does not
 * start a process (and a namespace) per key press. Exits when the bus connection is lost. */
#include <dbus/dbus.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
static DBusConnection*C;
static const char*dest="com.humanware.app.terminal";  /* "to=NAME" in a sequence sends it to NAME */
static void ev(unsigned char type,unsigned char st,unsigned code,unsigned char src){
  DBusMessage*m=dbus_message_new_method_call(dest,"/key_event",
    "hwcommon.key_event","onKeyEvent"); unsigned char mod=0;
  dbus_message_append_args(m,DBUS_TYPE_BYTE,&type,DBUS_TYPE_BYTE,&st,DBUS_TYPE_BYTE,&mod,
    DBUS_TYPE_UINT32,&code,DBUS_TYPE_BYTE,&src,DBUS_TYPE_INVALID);
  dbus_message_set_no_reply(m,TRUE);
  dbus_connection_send(C,m,0);dbus_connection_flush(C);dbus_message_unref(m);
}
static char to[256];
static void tuple(const char*t,unsigned char src){
  unsigned ty,s,c;
  if(!strncmp(t,"to=",3)){snprintf(to,sizeof to,"%s",t+3);dest=to;return;}
  if(sscanf(t,"%u:%u:%u",&ty,&s,&c)==3){ev((unsigned char)ty,(unsigned char)s,c,src);usleep(40000);}
}
static int serve(const char*fifo,const char*ack){
  unlink(fifo);
  if(mkfifo(fifo,0666)||chmod(fifo,0666)){perror("mkfifo");return 1;}
  int fd=open(fifo,O_RDWR);                 /* read-write: never sees end of file */
  FILE*in=fd<0?NULL:fdopen(fd,"r"),*out=fopen(ack,"w");
  if(!in||!out){perror("open");return 1;}
  chmod(ack,0644);
  char line[4096];
  while(fgets(line,sizeof line,in)){
    if(!dbus_connection_get_is_connected(C))return 1;
    char*save=NULL,*id=strtok_r(line," \n",&save),*src=strtok_r(NULL," \n",&save);
    if(!id||!src)continue;
    dest="com.humanware.app.terminal";
    for(char*t;(t=strtok_r(NULL," \n",&save));)tuple(t,(unsigned char)atoi(src));
    fprintf(out,"done %s\n",id);fflush(out);
  }
  return 0;
}
int main(int argc,char**argv){
  DBusError e;dbus_error_init(&e);C=dbus_bus_get(DBUS_BUS_SYSTEM,&e);
  if(!C){fprintf(stderr,"connect:%s\n",e.message);return 1;}
  dbus_connection_set_exit_on_disconnect(C,FALSE);
  if(argc==4&&!strcmp(argv[1],"--serve"))return serve(argv[2],argv[3]);
  unsigned char src=atoi(argv[1]);
  for(int i=2;i<argc;i++)tuple(argv[i],src);
  return 0;
}
