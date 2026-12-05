package org.oblp.editorbridge;

import java.time.Instant;
import java.time.ZonedDateTime;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeParseException;

/**
 * Shared official-bytebin cooldown plus bounded 429 retry budget for one engine.
 *
 * <p>Advisory only: a cooldown gates the next public request and never proves or
 * changes a write boundary. No header text, body or message is retained, and all
 * waiting uses the monotonic clock so a wall-clock jump cannot move a deadline.</p>
 */
final class RateLimit {
    /** Local advisory cooldown when a 429 carries no usable delay. Not a vendor quota. */
    static final long FALLBACK_SECONDS=60;
    /** Attempts for one already-authorized request: the initial try plus three retries. */
    static final int ATTEMPTS=4;
    /** Local backoff for a 429 without a usable delay; doubles per attempt, then capped. */
    static final long BACKOFF_MILLIS=2000;
    static final long BACKOFF_CAP_MILLIS=8000;
    /** Bound for a reported cooldown, matching the Python int bound on the wire. */
    static final long MAX_SECONDS=Integer.MAX_VALUE;
    private static final int MAX_HEADER=128;
    private static final long NANOS=1_000_000_000L;
    private static final int MAX_SHIFT=20;
    /** Remaining observation budget, on the monotonic clock, per admitted operation. */
    private static final ThreadLocal<Long> BUDGET=new ThreadLocal<>();

    /** Monotonic time source. Never the wall clock. */
    interface Clock { long nanos(); }
    static final Clock SYSTEM=System::nanoTime;

    private final Clock clock;
    private final Object gate=new Object();
    /** Monotonic deadline in nanos; Long.MIN_VALUE means no cooldown is active. */
    private volatile long deadline=Long.MIN_VALUE;

    RateLimit(Clock clock){this.clock=clock;}

    /** Official 429 on a public request; carries only the remaining whole seconds. */
    static final class Limited extends RuntimeException {
        final long seconds;
        Limited(long seconds){super("rate limited",null,false,false);this.seconds=clamp(seconds);}
    }

    /** Bounded, nonnegative seconds: an oversized value saturates instead of shrinking. */
    static long clamp(long seconds){return seconds<=0?0:Math.min(seconds,MAX_SECONDS);}
    /** Saturating add, so an extreme delay cannot wrap into a short one. */
    static long plus(long base,long delta){
        long sum=base+delta;
        return ((base^sum)&(delta^sum))<0?(delta>0?Long.MAX_VALUE:Long.MIN_VALUE):sum;
    }

    static void enter(long millis){
        BUDGET.set(plus(System.nanoTime(),Math.max(0,millis)*1_000_000L));
    }
    static void exit(){BUDGET.remove();}
    /** No observation window means no retry waiting. */
    static long remaining(){
        Long at=BUDGET.get();
        if(at==null)return 0;
        long left=at-System.nanoTime();
        return left<0?0:left;
    }

    private long leftNanos(){
        long until=deadline;
        if(until==Long.MIN_VALUE)return 0;
        long left=until-clock.nanos();
        return left<0?0:left;
    }
    /** Remaining whole seconds, rounded up without overflowing near Long.MAX_VALUE. */
    long remainingSeconds(){
        long left=leftNanos();
        if(left<=0)return 0;
        // left/NANOS rounded up, computed without any addition that could wrap.
        long whole=left/NANOS;
        return Math.min(MAX_SECONDS,left%NANOS==0?whole:whole+1);
    }
    /** Refuses before any public request is sent; never blocks a caller lock. */
    void check(){
        long seconds=remainingSeconds();
        if(seconds>0)throw new Limited(seconds);
    }
    /** Extends to the later deadline: concurrent callers take the max, a long value is never shortened. */
    void cooldown(long seconds){
        long at=plus(clock.nanos(),clamp(seconds)*NANOS);
        synchronized(gate){if(at>deadline)deadline=at;}
    }
    long seconds(String header){
        Long delta=parse(header);
        return delta==null?FALLBACK_SECONDS:delta;
    }

    /**
     * Wait before the next attempt: the remaining shared cooldown when one is already
     * published (so the same header is never spent twice), else the server delay, else a
     * bounded local backoff.
     */
    static long waitMillis(String header,int attempt,long cooldownRemaining){
        if(cooldownRemaining>0)return cooldownRemaining>Long.MAX_VALUE/1000?Long.MAX_VALUE:cooldownRemaining*1000;
        Long delta=parse(header);
        if(delta!=null)return delta>Long.MAX_VALUE/1000?Long.MAX_VALUE:delta*1000;
        long backoff=BACKOFF_MILLIS<<Math.min(MAX_SHIFT,Math.max(0,attempt-1));
        return Math.min(BACKOFF_CAP_MILLIS,backoff);
    }
    static long waitMillis(String header,int attempt){return waitMillis(header,attempt,0);}

    /**
     * Nonnegative delta seconds for delta-seconds or an HTTP date; null when absent or
     * malformed. Only a date is measured against the wall clock, and its remainder is
     * rounded up so the next attempt is never early.
     */
    static Long parse(String header){
        if(header==null)return null;
        String value=header.trim();
        if(value.isEmpty()||value.length()>MAX_HEADER)return null;
        if(value.chars().allMatch(c->c>='0'&&c<='9')){
            // Strip leading zeros first, so "00000000000" stays 0 instead of saturating.
            int lead=0;
            while(lead<value.length()-1&&value.charAt(lead)=='0')lead++;
            String digits=value.substring(lead);
            // Only a genuinely huge value saturates; a long one still parses exactly.
            if(digits.length()>18)return MAX_SECONDS;
            return Math.min(Long.parseLong(digits),MAX_SECONDS);
        }
        try{
            Instant at=ZonedDateTime.parse(value,DateTimeFormatter.RFC_1123_DATE_TIME).toInstant();
            long millis=at.toEpochMilli()-System.currentTimeMillis();
            if(millis<=0)return 0L;
            long ceiling=millis/1000+(millis%1000==0?0:1);
            return Math.min(ceiling,MAX_SECONDS);
        }catch(DateTimeParseException|ArithmeticException invalid){return null;}
    }

    /**
     * Waits only when the delay fits the remaining observation budget. A longer delay
     * ends the call instead of extending any deadline or pretending success.
     * Interruption propagates with the caller's flag restored.
     */
    static boolean await(long millis){
        if(millis<0)return false;
        if(millis==0)return true;
        // Compare like units: millis against the nanosecond budget, saturating on overflow.
        long needed=millis>Long.MAX_VALUE/1_000_000L?Long.MAX_VALUE:millis*1_000_000L;
        if(needed>remaining())return false;
        try{Thread.sleep(millis);}
        catch(InterruptedException interrupted){
            Thread.currentThread().interrupt();
            throw new BridgeError(503,"backend_unavailable","Official bytebin retry interrupted; outcome unconfirmed");
        }
        return true;
    }
    /** Controlled 429 for a request that was refused or not retried any further. */
    static BridgeError refused(long seconds){
        return new BridgeError(429,"rate_limited","Official bytebin rate limit; request not executed").retryAfter(clamp(seconds));
    }
}
