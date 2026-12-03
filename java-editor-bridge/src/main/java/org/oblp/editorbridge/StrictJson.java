package org.oblp.editorbridge;
import com.google.gson.*;
import com.google.gson.stream.*;
import java.io.*;
import java.util.*;
/** Reject duplicates/non-JSON numbers before Gson can silently normalize them. */
final class StrictJson {
 static JsonElement parse(String text) {
  try { JsonReader reader=new JsonReader(new StringReader(text));reader.setStrictness(Strictness.STRICT);JsonElement result=value(reader,0);if(reader.peek()!=JsonToken.END_DOCUMENT)throw BridgeError.bad("Trailing JSON data");return result; }
  catch(IOException|IllegalStateException|NumberFormatException e){throw BridgeError.bad("Invalid strict JSON");}
 }
 private static JsonElement value(JsonReader r,int depth)throws IOException {
  if(depth>32)throw BridgeError.bad("JSON nesting limit exceeded");
  return switch(r.peek()) {
   case BEGIN_OBJECT -> {r.beginObject();JsonObject o=new JsonObject();Set<String> names=new HashSet<>();while(r.hasNext()){String key=r.nextName();if(!names.add(key))throw BridgeError.bad("Duplicate JSON field");o.add(key,value(r,depth+1));}r.endObject();yield o;}
   case BEGIN_ARRAY -> {r.beginArray();JsonArray a=new JsonArray();while(r.hasNext())a.add(value(r,depth+1));r.endArray();yield a;}
   case STRING -> new JsonPrimitive(r.nextString());
   case BOOLEAN -> new JsonPrimitive(r.nextBoolean());
   case NULL -> {r.nextNull();yield JsonNull.INSTANCE;}
   case NUMBER -> {String n=r.nextString();if(n.length()>128)throw BridgeError.bad("JSON number too long");yield new JsonPrimitive(new java.math.BigDecimal(n));}
   default -> throw BridgeError.bad("Invalid JSON value");
  };
 }
}
