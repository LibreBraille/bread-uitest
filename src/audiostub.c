/* Minimal functional stub for com.humanware.service.audioserver.
 * Answers the bool queries the UI refresh path needs (hasActiveOutput,
 * isStreaming => false) so braille rendering proceeds, and logs playTTS text
 * to stderr => a capturable TTS/speech monitor. All other methods: empty reply. */
#include <dbus/dbus.h>
#include <stdio.h>
#include <string.h>
static const char* BOOLFALSE[]={"hasActiveOutput","isStreaming","isRecording",
  "isHeadsetUsed","isUsingBluetoothAudio",0};
static int boolfalse(const char*m){for(int i=0;BOOLFALSE[i];i++)if(!strcmp(m,BOOLFALSE[i]))return 1;return 0;}
static DBusHandlerResult handler(DBusConnection*c,DBusMessage*m,void*u){
  if(dbus_message_get_type(m)!=DBUS_MESSAGE_TYPE_METHOD_CALL)
    return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
  const char*member=dbus_message_get_member(m);
  DBusMessage*reply=dbus_message_new_method_return(m);
  if(member&&boolfalse(member)){
    dbus_bool_t v=FALSE;
    dbus_message_append_args(reply,DBUS_TYPE_BOOLEAN,&v,DBUS_TYPE_INVALID);
  } else if(member&&(!strcmp(member,"playTTS")||!strcmp(member,"playBatchTTS")
                     ||!strcmp(member,"streamFile")||!strcmp(member,"playFile"))){
    DBusMessageIter it;
    if(dbus_message_iter_init(m,&it)){
      do{ int t=dbus_message_iter_get_arg_type(&it);
          if(t==DBUS_TYPE_STRING){const char*s;dbus_message_iter_get_basic(&it,&s);
            fprintf(stderr,"[TTS] %s: \"%s\"\n",member,s);fflush(stderr);break;}
      }while(dbus_message_iter_next(&it));
    }
  }
  dbus_connection_send(c,reply,0); dbus_message_unref(reply);
  return DBUS_HANDLER_RESULT_HANDLED;
}
int main(void){
  DBusError e;dbus_error_init(&e);
  DBusConnection*c=dbus_bus_get(DBUS_BUS_SYSTEM,&e);
  if(!c){fprintf(stderr,"connect fail: %s\n",e.message);return 1;}
  dbus_bus_request_name(c,"com.humanware.service.audioserver",
    DBUS_NAME_FLAG_REPLACE_EXISTING|DBUS_NAME_FLAG_DO_NOT_QUEUE,&e);
  DBusObjectPathVTable vt; memset(&vt,0,sizeof vt); vt.message_function=handler;
  dbus_connection_register_object_path(c,"/audio_server",&vt,0);
  dbus_connection_register_fallback(c,"/",&vt,0);
  fprintf(stderr,"[audiostub] ready\n");fflush(stderr);
  while(dbus_connection_read_write_dispatch(c,-1)){}
  return 0;
}
