import com.sun.tools.attach.VirtualMachine;

/**
 * Tiny dynamic-attach helper using CubeMX's bundled jdk.attach module to load
 * the read-only CubeMXSwingObserver agent into an already-running STM32CubeMX JVM.
 */
public final class AttachHelper {
    public static void main(String[] args) throws Exception {
        if (args.length < 3) {
            System.err.println("Usage: AttachHelper <pid> <jarPath> <agentArgs>");
            System.exit(2);
        }
        String pid = args[0];
        String jarPath = args[1];
        String agentArgs = args[2];
        VirtualMachine vm = VirtualMachine.attach(pid);
        try {
            vm.loadAgent(jarPath, agentArgs);
        } finally {
            vm.detach();
        }
        System.out.println("ATTACHED_OK");
    }
}
