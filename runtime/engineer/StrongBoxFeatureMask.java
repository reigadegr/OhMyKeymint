package omk.strongbox;

import java.lang.reflect.Field;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.Map;

public final class StrongBoxFeatureMask {
    private static final String SYSTEM_CONFIG_CLASS = "com.android.server.SystemConfig";
    private static final String ZYGOTE_INIT_CLASS = "com.android.internal.os.ZygoteInit";
    private static final String STRONGBOX_FEATURE = "android.hardware.strongbox_keystore";

    private Method availableFeaturesBackup;
    private boolean removalLogged;

    private static native Method hook(Method target, Object owner, Method callback);

    public static void install() throws Exception {
        Class<?> systemConfig = loadSystemConfigClass();
        Method target = systemConfig.getDeclaredMethod("getAvailableFeatures");
        target.setAccessible(true);
        if (!Map.class.isAssignableFrom(target.getReturnType())) {
            throw new IllegalStateException("SystemConfig returned an unsupported feature map");
        }

        StrongBoxFeatureMask owner = new StrongBoxFeatureMask();
        Method callback = StrongBoxFeatureMask.class.getDeclaredMethod(
                "onAvailableFeatures", Object[].class);
        owner.availableFeaturesBackup = hook(target, owner, callback);
        if (owner.availableFeaturesBackup == null) {
            throw new IllegalStateException("SystemConfig feature hook failed");
        }
        owner.availableFeaturesBackup.setAccessible(true);
        System.err.println("OMK StrongBox feature hook installed");
    }

    private static Class<?> loadSystemConfigClass() throws ClassNotFoundException {
        ClassLoader contextLoader = Thread.currentThread().getContextClassLoader();
        Class<?> found = tryLoadSystemConfig(contextLoader);
        if (found != null) return found;

        ClassLoader systemLoader = ClassLoader.getSystemClassLoader();
        if (systemLoader != contextLoader) {
            found = tryLoadSystemConfig(systemLoader);
            if (found != null) return found;
        }

        ClassLoader serverLoader = resolveSystemServerClassLoader(systemLoader);
        if (serverLoader != null && serverLoader != contextLoader && serverLoader != systemLoader) {
            found = tryLoadSystemConfig(serverLoader);
            if (found != null) return found;
        }

        throw new ClassNotFoundException(SYSTEM_CONFIG_CLASS);
    }

    private static Class<?> tryLoadSystemConfig(ClassLoader loader) {
        if (loader == null) return null;
        try {
            return Class.forName(SYSTEM_CONFIG_CLASS, false, loader);
        } catch (ClassNotFoundException ignored) {
            return null;
        }
    }

    private static ClassLoader resolveSystemServerClassLoader(ClassLoader bootLoader) {
        try {
            Class<?> zygoteInit = Class.forName(ZYGOTE_INIT_CLASS, false, bootLoader);
            try {
                Field cached = zygoteInit.getDeclaredField("sCachedSystemServerClassLoader");
                cached.setAccessible(true);
                Object value = cached.get(null);
                if (value instanceof ClassLoader) {
                    return (ClassLoader) value;
                }
            } catch (Throwable ignored) {
            }
            for (String methodName : new String[] {
                    "getOrCreateSystemServerClassLoader",
                    "createSystemServerClassLoader"
            }) {
                try {
                    Method getter = zygoteInit.getDeclaredMethod(methodName);
                    getter.setAccessible(true);
                    Object value = getter.invoke(null);
                    if (value instanceof ClassLoader) {
                        return (ClassLoader) value;
                    }
                } catch (Throwable ignored) {
                }
            }
        } catch (Throwable ignored) {
        }
        return null;
    }

    public Object onAvailableFeatures(Object[] args) throws Throwable {
        Object result = invoke(availableFeaturesBackup, args[0], new Object[0]);
        if (!(result instanceof Map<?, ?>)) return result;
        Map<?, ?> features = (Map<?, ?>) result;

        try {
            if (features.remove(STRONGBOX_FEATURE) != null && !removalLogged) {
                removalLogged = true;
                System.err.println("OMK StrongBox feature declaration hidden");
            }
        } catch (Throwable error) {
            System.err.println("OMK StrongBox feature mask failed: " + error);
        }
        return result;
    }

    private static Object invoke(Method method, Object receiver, Object[] args) throws Throwable {
        try {
            return method.invoke(receiver, args);
        } catch (InvocationTargetException error) {
            throw error.getCause();
        }
    }
}
