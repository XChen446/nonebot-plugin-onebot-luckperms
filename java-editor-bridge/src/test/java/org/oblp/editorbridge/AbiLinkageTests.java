package org.oblp.editorbridge;

import java.lang.invoke.MethodType;
import java.lang.reflect.*;
import java.nio.file.*;
import java.util.*;

/** Test-only reflection: resolves exact javap constant-pool descriptors, never runtime fallback. */
public final class AbiLinkageTests {
    static String descriptor(Class<?> type){return type.descriptorString();}
    static boolean method(Class<?> type,String name,String desc,Set<Class<?>> seen) {
        if(type==null||!seen.add(type))return false;
        if(name.equals("<init>")){for(var c:type.getDeclaredConstructors())if(MethodType.methodType(void.class,c.getParameterTypes()).descriptorString().equals(desc))return true;return false;}
        for(var m:type.getDeclaredMethods())if(m.getName().equals(name)&&MethodType.methodType(m.getReturnType(),m.getParameterTypes()).descriptorString().equals(desc))return true;
        if(method(type.getSuperclass(),name,desc,seen))return true;
        for(var i:type.getInterfaces())if(method(i,name,desc,seen))return true;
        return false;
    }
    static boolean field(Class<?> type,String name,String desc,Set<Class<?>> seen) {
        if(type==null||!seen.add(type))return false;
        for(var f:type.getDeclaredFields())if(f.getName().equals(name)&&descriptor(f.getType()).equals(desc))return true;
        if(field(type.getSuperclass(),name,desc,seen))return true;
        for(var i:type.getInterfaces())if(field(i,name,desc,seen))return true;
        return false;
    }
    public static void main(String[] args)throws Exception {
        int methods=0,fields=0;List<String> failed=new ArrayList<>();
        for(String line:Files.readAllLines(Path.of(args[0]))) {
            String[] p=line.split("\\|",4);String owner=p[1].replace('/','.');
            try {
                Class<?> type=Class.forName(owner,false,AbiLinkageTests.class.getClassLoader());
                boolean ok=p[0].equals("Field")?field(type,p[2],p[3],new HashSet<>()):method(type,p[2],p[3],new HashSet<>());
                if(!ok)throw new NoSuchMethodException(line);
                if(p[0].equals("Field"))fields++;else methods++;
                System.out.println("RESOLVED "+line);
            } catch(ReflectiveOperationException|LinkageError e){failed.add(line+" required fix: "+e);}
        }
        if(!failed.isEmpty())throw new AssertionError(String.join("\n",failed));
        if(methods==0)throw new AssertionError("Empty official ABI extraction");
        System.out.println("PASS "+methods+" exact official method/constructor refs + "+fields+" field refs "+LpProfile.ID+" (descriptor linkage only; not socket/storage E2E)");
    }
}
