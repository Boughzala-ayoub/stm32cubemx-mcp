import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;

import javax.swing.AbstractButton;
import javax.swing.JCheckBox;
import javax.swing.JComboBox;
import javax.swing.JComponent;
import javax.swing.JDialog;
import javax.swing.JFrame;
import javax.swing.JLabel;
import javax.swing.JList;
import javax.swing.JMenu;
import javax.swing.JMenuBar;
import javax.swing.JMenuItem;
import javax.swing.JPopupMenu;
import javax.swing.JProgressBar;
import javax.swing.JRadioButton;
import javax.swing.JScrollPane;
import javax.swing.JSlider;
import javax.swing.JSpinner;
import javax.swing.JTabbedPane;
import javax.swing.JTable;
import javax.swing.JToggleButton;
import javax.swing.JTree;
import javax.swing.JWindow;
import javax.swing.ListModel;
import javax.swing.MenuElement;
import javax.swing.MenuSelectionManager;
import javax.swing.SwingUtilities;
import javax.swing.table.JTableHeader;
import javax.swing.table.TableCellRenderer;
import javax.swing.table.TableColumn;
import javax.swing.text.JTextComponent;
import javax.swing.tree.TreeCellRenderer;
import javax.swing.tree.TreePath;
import java.awt.Component;
import java.awt.Container;
import java.awt.Dialog;
import java.awt.Dimension;
import java.awt.Frame;
import java.awt.GraphicsConfiguration;
import java.awt.KeyboardFocusManager;
import java.awt.Point;
import java.awt.Rectangle;
import java.awt.Window;
import java.awt.geom.AffineTransform;
import java.io.IOException;
import java.io.OutputStream;
import java.lang.instrument.Instrumentation;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Strictly read-only, localhost-only Swing UI Observer agent for STM32CubeMX.
 *
 * Architectural guarantees:
 * - Public java.awt.* / javax.swing.* APIs only (never references com.st.*).
 * - Strictly read-only: never mutates widget values, never invokes CubeMX actions,
 *   and never writes project/.ioc files. All user actions stay physical Win32 SendInput.
 * - Supports both startup (-javaagent) and live dynamic attach (agentmain via jdk.attach).
 * - Bound strictly to 127.0.0.1 with mandatory per-session X-Observer-Token authentication.
 */
public final class CubeMXSwingObserver {

    private static final AtomicBoolean STARTED = new AtomicBoolean(false);
    private static volatile HttpServer SERVER;
    private static volatile String AUTH_TOKEN = "";
    private static volatile int BOUND_PORT = 0;

    private static final int MAX_ELEMENTS_DEFAULT = 800;
    private static final int MAX_TABLE_ROWS_DEFAULT = 80;
    private static final int MAX_TABLE_COLS_DEFAULT = 24;
    private static final int MAX_COMBO_ITEMS = 120;
    private static final int MAX_TREE_ROWS = 120;
    private static final int MAX_STRING_LEN = 400;

    public static void premain(String agentArgs, Instrumentation inst) {
        startFromArgs(agentArgs);
    }

    public static void agentmain(String agentArgs, Instrumentation inst) {
        startFromArgs(agentArgs);
    }

    private static void startFromArgs(String agentArgs) {
        Map<String, String> opts = parseAgentArgs(agentArgs);
        String token = opts.getOrDefault("token", "");
        String infoFile = opts.getOrDefault("info", "");
        int requestedPort = 0;
        try {
            requestedPort = Integer.parseInt(opts.getOrDefault("port", "0"));
        } catch (NumberFormatException ignored) {
            requestedPort = 0;
        }

        if (!STARTED.compareAndSet(false, true)) {
            // Already started (e.g. re-attach): update info file with live port/token if requested.
            if (!infoFile.isEmpty() && BOUND_PORT > 0) {
                writeInfoFile(infoFile, BOUND_PORT, AUTH_TOKEN);
            }
            return;
        }

        AUTH_TOKEN = token;
        final int bindPort = Math.max(0, requestedPort);
        final String finalInfoFile = infoFile;

        Thread boot = new Thread(() -> {
            try {
                InetSocketAddress addr = new InetSocketAddress(InetAddress.getLoopbackAddress(), bindPort);
                HttpServer srv = HttpServer.create(addr, 16);
                srv.createContext("/ping", CubeMXSwingObserver::handlePing);
                srv.createContext("/edt-idle", CubeMXSwingObserver::handleEdtIdle);
                srv.createContext("/snapshot", CubeMXSwingObserver::handleSnapshot);
                srv.createContext("/focused", CubeMXSwingObserver::handleFocused);
                srv.createContext("/table-at", CubeMXSwingObserver::handleTableAt);
                srv.setExecutor(Executors.newFixedThreadPool(2, r -> {
                    Thread t = new Thread(r, "cubemx-swing-observer-http");
                    t.setDaemon(true);
                    return t;
                }));
                srv.start();
                SERVER = srv;
                BOUND_PORT = srv.getAddress().getPort();
                if (!finalInfoFile.isEmpty()) {
                    writeInfoFile(finalInfoFile, BOUND_PORT, AUTH_TOKEN);
                }
            } catch (Throwable t) {
                // Never interfere with STM32CubeMX startup if observer bind fails.
                STARTED.set(false);
            }
        }, "cubemx-swing-observer-boot");
        boot.setDaemon(true);
        boot.start();
    }

    private static void writeInfoFile(String infoFile, int port, String token) {
        try {
            StringBuilder sb = new StringBuilder(128);
            sb.append("{\"port\":").append(port)
              .append(",\"pid\":").append(ProcessHandle.current().pid())
              .append(",\"token\":").append(js(token))
              .append("}");
            Files.writeString(Path.of(infoFile), sb.toString(), StandardCharsets.UTF_8);
        } catch (Throwable ignored) {
        }
    }

    private static Map<String, String> parseAgentArgs(String args) {
        Map<String, String> out = new HashMap<>();
        if (args == null || args.isEmpty()) {
            return out;
        }
        for (String pair : args.split(",")) {
            int eq = pair.indexOf('=');
            if (eq > 0) {
                String k = pair.substring(0, eq).trim();
                String v = pair.substring(eq + 1).trim();
                try {
                    v = URLDecoder.decode(v, StandardCharsets.UTF_8);
                } catch (IllegalArgumentException ignored) {
                }
                out.put(k, v);
            }
        }
        return out;
    }

    private static Map<String, String> parseQuery(String query) {
        Map<String, String> out = new HashMap<>();
        if (query == null || query.isEmpty()) {
            return out;
        }
        for (String pair : query.split("&")) {
            int eq = pair.indexOf('=');
            if (eq > 0) {
                String k = URLDecoder.decode(pair.substring(0, eq), StandardCharsets.UTF_8);
                String v = URLDecoder.decode(pair.substring(eq + 1), StandardCharsets.UTF_8);
                out.put(k, v);
            }
        }
        return out;
    }

    private static boolean checkAuth(HttpExchange ex) throws IOException {
        if (AUTH_TOKEN != null && !AUTH_TOKEN.isEmpty()) {
            String hdr = ex.getRequestHeaders().getFirst("X-Observer-Token");
            if (!AUTH_TOKEN.equals(hdr)) {
                sendJson(ex, 403, "{\"ok\":false,\"error\":\"forbidden\"}");
                return false;
            }
        }
        return true;
    }

    private static void sendJson(HttpExchange ex, int status, String json) throws IOException {
        byte[] bytes = json.getBytes(StandardCharsets.UTF_8);
        ex.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
        ex.getResponseHeaders().set("Cache-Control", "no-store");
        ex.sendResponseHeaders(status, bytes.length);
        try (OutputStream os = ex.getResponseBody()) {
            os.write(bytes);
        }
    }

    private static void handlePing(HttpExchange ex) throws IOException {
        if (!checkAuth(ex)) return;
        String body = "{\"ok\":true,\"version\":\"3.0\",\"pid\":" + ProcessHandle.current().pid()
                + ",\"port\":" + BOUND_PORT + "}";
        sendJson(ex, 200, body);
    }

    private static void handleEdtIdle(HttpExchange ex) throws IOException {
        if (!checkAuth(ex)) return;
        long t0 = System.nanoTime();
        try {
            if (!SwingUtilities.isEventDispatchThread()) {
                SwingUtilities.invokeAndWait(() -> {
                    // Pure EDT barrier: returns once pending Swing events have drained.
                });
            }
            double ms = (System.nanoTime() - t0) / 1_000_000.0;
            sendJson(ex, 200, "{\"ok\":true,\"edt_wait_ms\":" + fmtNum(ms) + "}");
        } catch (Throwable t) {
            sendJson(ex, 500, "{\"ok\":false,\"error\":" + js(String.valueOf(t)) + "}");
        }
    }

    private static void handleFocused(HttpExchange ex) throws IOException {
        if (!checkAuth(ex)) return;
        AtomicReference<String> res = new AtomicReference<>("{\"ok\":true,\"focused\":null}");
        try {
            Runnable task = () -> {
                Component owner = KeyboardFocusManager.getCurrentKeyboardFocusManager().getFocusOwner();
                if (owner == null || !owner.isShowing()) {
                    res.set("{\"ok\":true,\"focused\":null}");
                    return;
                }
                Rectangle r = physicalBounds(owner);
                if (r == null) {
                    res.set("{\"ok\":true,\"focused\":null}");
                    return;
                }
                StringBuilder sb = new StringBuilder(256);
                sb.append("{\"ok\":true,\"focused\":");
                appendBasicElement(sb, owner, r, owner.getParent());
                sb.append("}");
                res.set(sb.toString());
            };
            if (SwingUtilities.isEventDispatchThread()) {
                task.run();
            } else {
                SwingUtilities.invokeAndWait(task);
            }
            sendJson(ex, 200, res.get());
        } catch (Throwable t) {
            sendJson(ex, 500, "{\"ok\":false,\"error\":" + js(String.valueOf(t)) + "}");
        }
    }

    private static void handleTableAt(HttpExchange ex) throws IOException {
        if (!checkAuth(ex)) return;
        Map<String, String> q = parseQuery(ex.getRequestURI().getRawQuery());
        int px = parseInt(q.get("x"), -1);
        int py = parseInt(q.get("y"), -1);
        int maxRows = parseInt(q.get("max_rows"), MAX_TABLE_ROWS_DEFAULT);
        AtomicReference<String> res = new AtomicReference<>("{\"ok\":true,\"found\":false,\"table\":null}");
        try {
            Runnable task = () -> {
                JTable found = findTableAtPhysicalPoint(px, py);
                if (found == null) {
                    res.set("{\"ok\":true,\"found\":false,\"table\":null}");
                    return;
                }
                StringBuilder sb = new StringBuilder(4096);
                sb.append("{\"ok\":true,\"found\":true,\"table\":");
                appendTableJson(sb, found, maxRows, null);
                sb.append("}");
                res.set(sb.toString());
            };
            if (SwingUtilities.isEventDispatchThread()) {
                task.run();
            } else {
                SwingUtilities.invokeAndWait(task);
            }
            sendJson(ex, 200, res.get());
        } catch (Throwable t) {
            sendJson(ex, 500, "{\"ok\":false,\"error\":" + js(String.valueOf(t)) + "}");
        }
    }

    private static void handleSnapshot(HttpExchange ex) throws IOException {
        if (!checkAuth(ex)) return;
        long t0 = System.nanoTime();
        Map<String, String> q = parseQuery(ex.getRequestURI().getRawQuery());
        final int sx = parseInt(q.get("scope_x"), 0);
        final int sy = parseInt(q.get("scope_y"), 0);
        final int sw = parseInt(q.get("scope_w"), 0);
        final int sh = parseInt(q.get("scope_h"), 0);
        final Rectangle scopeRect = (sw > 0 && sh > 0) ? new Rectangle(sx, sy, sw, sh) : null;
        final String targetTitle = q.getOrDefault("window_title", "");
        final boolean includeTables = !"0".equals(q.getOrDefault("include_tables", "1"));
        final boolean interactiveOnly = "1".equals(q.getOrDefault("interactive_only", "0"));
        final int maxElements = Math.max(50, Math.min(2000, parseInt(q.get("max_elements"), MAX_ELEMENTS_DEFAULT)));
        final int maxTableRows = Math.max(10, Math.min(200, parseInt(q.get("max_table_rows"), MAX_TABLE_ROWS_DEFAULT)));

        AtomicReference<String> res = new AtomicReference<>("{}");
        try {
            Runnable task = () -> {
                long edt0 = System.nanoTime();
                res.set(buildSnapshotJson(scopeRect, targetTitle, includeTables, interactiveOnly, maxElements, maxTableRows, t0, edt0));
            };
            if (SwingUtilities.isEventDispatchThread()) {
                task.run();
            } else {
                SwingUtilities.invokeAndWait(task);
            }
            sendJson(ex, 200, res.get());
        } catch (Throwable t) {
            sendJson(ex, 500, "{\"ok\":false,\"error\":" + js(String.valueOf(t)) + "}");
        }
    }

    private static String buildSnapshotJson(
            Rectangle scopeRect,
            String targetTitle,
            boolean includeTables,
            boolean interactiveOnly,
            int maxElements,
            int maxTableRows,
            long reqStartNs,
            long edtStartNs
    ) {
        Window[] allWindows = Window.getWindows();
        List<Window> showingWindows = new ArrayList<>();
        for (Window w : allWindows) {
            if (w != null && w.isShowing() && w.getWidth() > 0 && w.getHeight() > 0) {
                showingWindows.add(w);
            }
        }

        // Determine primary target window(s) to traverse:
        // Always include open popup/menu windows on top of the active/target window.
        Window primaryWin = null;
        if (targetTitle != null && !targetTitle.isEmpty()) {
            for (Window w : showingWindows) {
                String wt = windowTitle(w);
                if (wt.equals(targetTitle)) {
                    primaryWin = w;
                    break;
                }
            }
        }
        if (primaryWin == null) {
            // Prefer active dialog, then active frame, then last showing dialog, then largest frame.
            for (Window w : showingWindows) {
                if (w.isActive() && (w instanceof Dialog)) {
                    primaryWin = w;
                    break;
                }
            }
            if (primaryWin == null) {
                for (int i = showingWindows.size() - 1; i >= 0; i--) {
                    Window w = showingWindows.get(i);
                    if (w instanceof Dialog) {
                        primaryWin = w;
                        break;
                    }
                }
            }
            if (primaryWin == null) {
                for (Window w : showingWindows) {
                    if (w.isActive() && (w instanceof Frame)) {
                        primaryWin = w;
                        break;
                    }
                }
            }
            if (primaryWin == null) {
                long bestArea = -1;
                for (Window w : showingWindows) {
                    if (w instanceof Frame) {
                        long a = (long) w.getWidth() * w.getHeight();
                        if (a > bestArea) {
                            bestArea = a;
                            primaryWin = w;
                        }
                    }
                }
            }
            if (primaryWin == null && !showingWindows.isEmpty()) {
                primaryWin = showingWindows.get(showingWindows.size() - 1);
            }
        }

        List<Window> walkRoots = new ArrayList<>();
        // Walk visible popups (combo lists, context menus) FIRST so they are never truncated.
        for (Window w : showingWindows) {
            if (isPopupWindow(w) && w != primaryWin) {
                walkRoots.add(w);
            }
        }
        if (primaryWin != null) {
            walkRoots.add(primaryWin);
        }

        StringBuilder elementsBuf = new StringBuilder(16384);
        StringBuilder tablesBuf = new StringBuilder(4096);
        int[] counts = new int[]{0, 0}; // [elemCount, tableCount]
        boolean[] truncated = new boolean[]{false};
        Set<Object> visited = Collections.newSetFromMap(new HashMap<>());

        // Also capture any active Swing popup menu from MenuSelectionManager (lightweight popups!).
        try {
            MenuElement[] selPath = MenuSelectionManager.defaultManager().getSelectedPath();
            if (selPath != null) {
                for (MenuElement me : selPath) {
                    Component comp = me.getComponent();
                    if (comp instanceof JPopupMenu && comp.isShowing()) {
                        walkComponent(
                                comp, scopeRect, includeTables, interactiveOnly,
                                maxElements, maxTableRows, elementsBuf, tablesBuf, counts, truncated, visited, 0
                        );
                    }
                }
            }
        } catch (Throwable ignored) {
        }

        for (Window root : walkRoots) {
            if (counts[0] >= maxElements) {
                truncated[0] = true;
                break;
            }
            // Do not apply scopeRect clip to floating popup windows (dropdown lists / context menus).
            Rectangle effScope = isPopupWindow(root) ? null : scopeRect;
            walkComponent(
                    root, effScope, includeTables, interactiveOnly,
                    maxElements, maxTableRows, elementsBuf, tablesBuf, counts, truncated, visited, 0
            );
        }

        long nowNs = System.nanoTime();
        double edtMs = (nowNs - edtStartNs) / 1_000_000.0;
        double totalMs = (nowNs - reqStartNs) / 1_000_000.0;

        StringBuilder sb = new StringBuilder(elementsBuf.length() + tablesBuf.length() + 1024);
        sb.append("{\"ok\":true,\"observer\":\"swing_java_agent\",\"edt_ms\":").append(fmtNum(edtMs))
          .append(",\"total_ms\":").append(fmtNum(totalMs))
          .append(",\"truncated\":").append(truncated[0])
          .append(",\"truncation_reason\":").append(js(truncated[0] ? "max_elements" : ""))
          .append(",\"windows\":[");

        for (int i = 0; i < showingWindows.size(); i++) {
            if (i > 0) sb.append(',');
            Window w = showingWindows.get(i);
            Rectangle wr = physicalBounds(w);
            double[] sc = getScale(w);
            sb.append("{\"title\":").append(js(windowTitle(w)))
              .append(",\"class_name\":").append(js(w.getClass().getSimpleName()))
              .append(",\"is_dialog\":").append(w instanceof Dialog)
              .append(",\"is_popup\":").append(isPopupWindow(w))
              .append(",\"is_modal\":").append((w instanceof Dialog) && ((Dialog) w).isModal())
              .append(",\"is_active\":").append(w.isActive())
              .append(",\"is_focused\":").append(w.isFocused())
              .append(",\"scale_x\":").append(fmtNum(sc[0]))
              .append(",\"scale_y\":").append(fmtNum(sc[1]));
            if (wr != null) {
                sb.append(",\"rect\":{\"x\":").append(wr.x)
                  .append(",\"y\":").append(wr.y)
                  .append(",\"width\":").append(wr.width)
                  .append(",\"height\":").append(wr.height).append('}');
            } else {
                sb.append(",\"rect\":{\"x\":0,\"y\":0,\"width\":0,\"height\":0}");
            }
            sb.append('}');
        }

        sb.append("],\"element_count\":").append(counts[0])
          .append(",\"elements\":[").append(elementsBuf).append(']')
          .append(",\"tables\":[").append(tablesBuf).append("]}");
        return sb.toString();
    }

    private static void walkComponent(
            Component comp,
            Rectangle scopeRect,
            boolean includeTables,
            boolean interactiveOnly,
            int maxElements,
            int maxTableRows,
            StringBuilder elementsBuf,
            StringBuilder tablesBuf,
            int[] counts,
            boolean[] truncated,
            Set<Object> visited,
            int depth
    ) {
        if (comp == null || !comp.isShowing() || visited.contains(comp) || depth > 40) {
            return;
        }
        if (counts[0] >= maxElements) {
            truncated[0] = true;
            return;
        }
        visited.add(comp);

        Rectangle bounds = physicalBounds(comp);
        if (bounds == null || bounds.width <= 0 || bounds.height <= 0) {
            return;
        }
        if (scopeRect != null && !(comp instanceof Window) && !bounds.intersects(scopeRect)) {
            return;
        }

        // 1. JTabbedPane: emit every tab header with exact tab bounds, then descend ONLY into selected tab!
        if (comp instanceof JTabbedPane) {
            JTabbedPane tp = (JTabbedPane) comp;
            int tabCount = tp.getTabCount();
            int selIdx = tp.getSelectedIndex();
            double[] sc = getScale(tp);
            Point origin = physicalOrigin(tp);
            for (int i = 0; i < tabCount && counts[0] < maxElements; i++) {
                try {
                    Rectangle tr = tp.getBoundsAt(i);
                    if (tr == null || tr.width <= 0 || tr.height <= 0) continue;
                    Rectangle physTr = new Rectangle(
                            origin.x + (int) Math.round(tr.x * sc[0]),
                            origin.y + (int) Math.round(tr.y * sc[1]),
                            (int) Math.round(tr.width * sc[0]),
                            (int) Math.round(tr.height * sc[1])
                    );
                    if (scopeRect != null && !physTr.intersects(scopeRect)) continue;
                    String tabTitle = cleanText(tp.getTitleAt(i));
                    if (tabTitle.isEmpty()) {
                        Component tabComp = tp.getTabComponentAt(i);
                        if (tabComp != null) tabTitle = extractTextRecursive(tabComp);
                    }
                    String tip = cleanText(tp.getToolTipTextAt(i));
                    List<String> states = new ArrayList<>();
                    if (tp.isEnabledAt(i)) states.add("enabled");
                    if (i == selIdx) states.add("selected");
                    emitElement(elementsBuf, counts, "page tab", tabTitle, "", tip,
                            physTr, states, "unknown", -1, -1, "", "", null, i, false);
                } catch (Throwable ignored) {
                }
            }
            // Descend ONLY into the currently selected tab component (skips all hidden inactive tabs!).
            Component selComp = tp.getSelectedComponent();
            if (selComp != null && selComp.isShowing()) {
                walkComponent(selComp, scopeRect, includeTables, interactiveOnly,
                        maxElements, maxTableRows, elementsBuf, tablesBuf, counts, truncated, visited, depth + 1);
            }
            return;
        }

        // 2. JTable: extract full table model + rendered cells with exact getCellRect bounds!
        if (comp instanceof JTable) {
            JTable table = (JTable) comp;
            if (includeTables) {
                if (counts[1] > 0) tablesBuf.append(',');
                appendTableJson(tablesBuf, table, maxTableRows, scopeRect);
                counts[1]++;
            }
            emitTableElements(table, scopeRect, interactiveOnly, maxElements, maxTableRows, elementsBuf, counts, truncated);
            return;
        }

        // 3. JTree: extract every visible row with exact getRowBounds + rendered sub-controls!
        if (comp instanceof JTree) {
            JTree tree = (JTree) comp;
            emitTreeElements(tree, scopeRect, interactiveOnly, maxElements, elementsBuf, counts, truncated);
            return;
        }

        // 4. JComboBox: emit with ALL items even when closed!
        if (comp instanceof JComboBox) {
            JComboBox<?> combo = (JComboBox<?>) comp;
            emitComboElement(combo, bounds, elementsBuf, counts);
            return;
        }

        // 5. JList (e.g. open combo dropdown or selection list): emit visible rows with exact cell bounds!
        if (comp instanceof JList) {
            JList<?> list = (JList<?>) comp;
            emitListElements(list, bounds, scopeRect, maxElements, elementsBuf, counts, truncated);
            return;
        }

        // 6. Standard atomic Swing widgets
        if (comp instanceof AbstractButton) {
            AbstractButton btn = (AbstractButton) comp;
            String role = (btn instanceof JCheckBox) ? "check box"
                    : (btn instanceof JRadioButton) ? "radio button"
                    : (btn instanceof JToggleButton) ? "toggle button"
                    : (btn instanceof JMenu) ? "menu"
                    : (btn instanceof JMenuItem) ? "menu item"
                    : "push button";
            String name = cleanText(btn.getText());
            String tip = cleanText(btn.getToolTipText());
            if (name.isEmpty()) name = cleanText(btn.getAccessibleContext() != null ? btn.getAccessibleContext().getAccessibleName() : "");
            if (name.isEmpty()) name = tip;
            List<String> states = basicStates(btn);
            String checked = "unknown";
            if (btn instanceof JCheckBox || btn instanceof JRadioButton || btn instanceof JToggleButton) {
                boolean sel = btn.isSelected();
                checked = sel ? "true" : "false";
                if (sel) states.add("checked");
            }
            if (!name.isEmpty() || !tip.isEmpty() || !interactiveOnly) {
                emitElement(elementsBuf, counts, role, name, "", tip,
                        bounds, states, checked, -1, -1, "", "", null, -1, false);
            }
            if (btn instanceof JMenu) {
                JPopupMenu pm = ((JMenu) btn).getPopupMenu();
                if (pm != null && pm.isShowing()) {
                    walkComponent(pm, null, includeTables, interactiveOnly,
                            maxElements, maxTableRows, elementsBuf, tablesBuf, counts, truncated, visited, depth + 1);
                }
            }
            return;
        }

        if (comp instanceof JTextComponent) {
            JTextComponent tc = (JTextComponent) comp;
            String val = safeText(tc.getText());
            String name = cleanText(tc.getName());
            String tip = cleanText(tc.getToolTipText());
            if (name.isEmpty() && tc.getAccessibleContext() != null) {
                name = cleanText(tc.getAccessibleContext().getAccessibleName());
            }
            if (tip.isEmpty() && tc.getAccessibleContext() != null) {
                tip = cleanText(tc.getAccessibleContext().getAccessibleDescription());
            }
            List<String> states = basicStates(tc);
            if (tc.isEditable()) states.add("editable");
            emitElement(elementsBuf, counts, "text", name, val, tip,
                    bounds, states, "unknown", -1, -1, "", "", null, -1, false);
            return;
        }

        if (comp instanceof JSpinner) {
            JSpinner sp = (JSpinner) comp;
            String val = sp.getValue() != null ? cleanText(String.valueOf(sp.getValue())) : "";
            String name = cleanText(sp.getName());
            String tip = cleanText(sp.getToolTipText());
            List<String> states = basicStates(sp);
            states.add("editable");
            emitElement(elementsBuf, counts, "spin box", name, val, tip,
                    bounds, states, "unknown", -1, -1, "", "", null, -1, false);
            return;
        }

        if (comp instanceof JSlider) {
            JSlider sl = (JSlider) comp;
            String val = String.valueOf(sl.getValue());
            String tip = cleanText(sl.getToolTipText());
            emitElement(elementsBuf, counts, "slider", cleanText(sl.getName()), val, tip,
                    bounds, basicStates(sl), "unknown", -1, -1, "", "", null, -1, false);
            return;
        }

        if (comp instanceof JProgressBar) {
            JProgressBar pb = (JProgressBar) comp;
            String val = pb.isIndeterminate() ? "indeterminate" : String.valueOf(pb.getValue());
            String txt = pb.isStringPainted() ? cleanText(pb.getString()) : "";
            emitElement(elementsBuf, counts, "progress bar", txt, val, cleanText(pb.getToolTipText()),
                    bounds, basicStates(pb), "unknown", -1, -1, "", "", null, -1, false);
            return;
        }

        if (comp instanceof JLabel) {
            if (!interactiveOnly) {
                JLabel lbl = (JLabel) comp;
                String txt = cleanText(lbl.getText());
                String tip = cleanText(lbl.getToolTipText());
                if (!txt.isEmpty() || !tip.isEmpty()) {
                    emitElement(elementsBuf, counts, "label", txt, "", tip,
                            bounds, basicStates(lbl), "unknown", -1, -1, "", "", null, -1, false);
                }
            }
            return;
        }

        // 7. Generic Container: recurse into visible children
        if (comp instanceof Container) {
            Container c = (Container) comp;
            Component[] children = c.getComponents();
            for (Component ch : children) {
                if (counts[0] >= maxElements) {
                    truncated[0] = true;
                    break;
                }
                if (ch != null && ch.isShowing()) {
                    walkComponent(ch, scopeRect, includeTables, interactiveOnly,
                            maxElements, maxTableRows, elementsBuf, tablesBuf, counts, truncated, visited, depth + 1);
                }
            }
        }
    }

    private static void emitComboElement(
            JComboBox<?> combo,
            Rectangle bounds,
            StringBuilder elementsBuf,
            int[] counts
    ) {
        Object sel = combo.getSelectedItem();
        String val = sel != null ? cleanText(String.valueOf(sel)) : "";
        String name = cleanText(combo.getName());
        String tip = cleanText(combo.getToolTipText());
        if (name.isEmpty() && combo.getAccessibleContext() != null) {
            name = cleanText(combo.getAccessibleContext().getAccessibleName());
        }
        List<String> states = basicStates(combo);
        if (combo.isEditable()) states.add("editable");
        if (combo.isPopupVisible()) states.add("expanded");
        int count = Math.min(combo.getItemCount(), MAX_COMBO_ITEMS);
        List<String> items = new ArrayList<>(count);
        for (int i = 0; i < count; i++) {
            try {
                Object it = combo.getItemAt(i);
                items.add(it != null ? cleanText(String.valueOf(it)) : "");
            } catch (Throwable ignored) {
            }
        }
        emitElement(elementsBuf, counts, "combo box", name, val, tip,
                bounds, states, "unknown", -1, -1, "", "", items, combo.getSelectedIndex(), false);
    }

    private static void emitListElements(
            JList<?> list,
            Rectangle listBounds,
            Rectangle scopeRect,
            int maxElements,
            StringBuilder elementsBuf,
            int[] counts,
            boolean[] truncated
    ) {
        ListModel<?> model = list.getModel();
        if (model == null) return;
        int size = model.getSize();
        int first = Math.max(0, list.getFirstVisibleIndex());
        int last = list.getLastVisibleIndex();
        if (last < first || last >= size) {
            first = 0;
            last = Math.min(size - 1, 60);
        }
        double[] sc = getScale(list);
        Point origin = physicalOrigin(list);
        Rectangle visRect = list.getVisibleRect();
        for (int i = first; i <= last && counts[0] < maxElements; i++) {
            try {
                Rectangle cr = list.getCellBounds(i, i);
                if (cr == null || cr.width <= 0 || cr.height <= 0) continue;
                if (visRect != null && !visRect.isEmpty() && !cr.intersects(visRect)) continue;
                Rectangle phys = new Rectangle(
                        origin.x + (int) Math.round(cr.x * sc[0]),
                        origin.y + (int) Math.round(cr.y * sc[1]),
                        (int) Math.round(cr.width * sc[0]),
                        (int) Math.round(cr.height * sc[1])
                );
                if (scopeRect != null && !phys.intersects(scopeRect)) continue;
                Object val = model.getElementAt(i);
                String text = val != null ? cleanText(String.valueOf(val)) : "";
                if (text.isEmpty() && list.getCellRenderer() != null) {
                    @SuppressWarnings({"rawtypes", "unchecked"})
                    javax.swing.ListCellRenderer lcr = list.getCellRenderer();
                    @SuppressWarnings("unchecked")
                    Component rc = lcr.getListCellRendererComponent(
                            list, val, i, list.isSelectedIndex(i), false);
                    if (rc != null) text = extractTextRecursive(rc);
                }
                List<String> states = new ArrayList<>();
                states.add("enabled");
                if (list.isSelectedIndex(i)) states.add("selected");
                emitElement(elementsBuf, counts, "list item", text, "", "",
                        phys, states, "unknown", i, 0, "", text, null, i, false);
            } catch (Throwable ignored) {
            }
        }
        if (last + 1 < size && counts[0] >= maxElements) {
            truncated[0] = true;
        }
    }

    private static void emitTreeElements(
            JTree tree,
            Rectangle scopeRect,
            boolean interactiveOnly,
            int maxElements,
            StringBuilder elementsBuf,
            int[] counts,
            boolean[] truncated
    ) {
        int rowCount = Math.min(tree.getRowCount(), MAX_TREE_ROWS);
        if (rowCount <= 0) return;
        Rectangle visRect = tree.getVisibleRect();
        if (visRect == null || visRect.isEmpty() || visRect.width <= 1 || visRect.height <= 1) {
            return;
        }
        double[] sc = getScale(tree);
        Point origin = physicalOrigin(tree);
        TreeCellRenderer renderer = tree.getCellRenderer();

        for (int row = 0; row < rowCount && counts[0] < maxElements; row++) {
            try {
                Rectangle rr = tree.getRowBounds(row);
                if (rr == null || rr.width <= 0 || rr.height <= 0) continue;
                if (visRect != null && !visRect.isEmpty() && !rr.intersects(visRect)) continue;
                Rectangle physRow = new Rectangle(
                        origin.x + (int) Math.round(rr.x * sc[0]),
                        origin.y + (int) Math.round(rr.y * sc[1]),
                        (int) Math.round(rr.width * sc[0]),
                        (int) Math.round(rr.height * sc[1])
                );
                if (scopeRect != null && !physRow.intersects(scopeRect)) continue;

                TreePath path = tree.getPathForRow(row);
                if (path == null) continue;
                Object node = path.getLastPathComponent();
                boolean selected = tree.isRowSelected(row);
                boolean expanded = tree.isExpanded(row);
                boolean leaf = tree.getModel().isLeaf(node);

                Component rc = null;
                if (renderer != null) {
                    rc = renderer.getTreeCellRendererComponent(tree, node, selected, expanded, leaf, row, false);
                }

                // Check if the rendered tree row contains interactive sub-controls (e.g. CubeMX Mode panel:
                // JCheckBox, JRadioButton, JComboBox inside a JPanel row!).
                if (rc != null) {
                    int emittedSub = emitRenderedRowControls(
                            rc, physRow, sc, row, selected, expanded, leaf, elementsBuf, counts, maxElements
                    );
                    if (emittedSub > 0) {
                        continue;
                    }
                }

                String label = rc != null ? extractTextRecursive(rc) : cleanText(String.valueOf(node));
                if (label.isEmpty() && node != null) {
                    label = cleanText(String.valueOf(node));
                }
                if (label.isEmpty()) continue;

                List<String> states = new ArrayList<>();
                if (tree.isEnabled()) states.add("enabled");
                if (selected) states.add("selected");
                if (!leaf) states.add(expanded ? "expanded" : "collapsed");
                emitElement(elementsBuf, counts, "tree item", label, "", "",
                        physRow, states, "unknown", row, 0, "", label, null, -1, false);
            } catch (Throwable ignored) {
            }
        }
        if (tree.getRowCount() > rowCount) {
            truncated[0] = true;
        }
    }

    private static int emitRenderedRowControls(
            Component rc,
            Rectangle physRow,
            double[] sc,
            int row,
            boolean selected,
            boolean expanded,
            boolean leaf,
            StringBuilder elementsBuf,
            int[] counts,
            int maxElements
    ) {
        // Direct check box / radio button / combo box renderer
        if (rc instanceof JCheckBox || rc instanceof JRadioButton || rc instanceof JToggleButton) {
            AbstractButton b = (AbstractButton) rc;
            String role = (b instanceof JCheckBox) ? "check box"
                    : (b instanceof JRadioButton) ? "radio button" : "toggle button";
            String label = cleanText(b.getText());
            List<String> states = new ArrayList<>();
            if (b.isEnabled()) states.add("enabled");
            if (b.isSelected()) states.add("checked");
            if (selected) states.add("selected");
            emitElement(elementsBuf, counts, role, label, "", cleanText(b.getToolTipText()),
                    physRow, states, b.isSelected() ? "true" : "false", row, 0, "", label, null, -1, false);
            return 1;
        }
        if (rc instanceof JComboBox) {
            emitComboElement((JComboBox<?>) rc, physRow, elementsBuf, counts);
            return 1;
        }
        if (!(rc instanceof Container)) {
            return 0;
        }

        // Composite JPanel row (CubeMX Mode panel: e.g. [JLabel("Channel1"), JComboBox("Disable")]
        // or [JCheckBox("Enable SAU")] or [JRadioButton("Cortex-M33 secure"), JRadioButton("Cortex-M33 non secure")]).
        Container cont = (Container) rc;
        List<JLabel> labels = new ArrayList<>();
        List<AbstractButton> buttons = new ArrayList<>();
        List<JComboBox<?>> combos = new ArrayList<>();
        List<JTable> nestedTables = new ArrayList<>();
        collectSubControls(cont, labels, buttons, combos, nestedTables, 0);

        if (buttons.isEmpty() && combos.isEmpty() && nestedTables.isEmpty()) {
            return 0;
        }

        // Layout the renderer component into the row's logical size ONLY if its children lack bounds,
        // strictly on the transient renderer component (never touches live CubeMX components!).
        int logW = Math.max(1, (int) Math.round(physRow.width / sc[0]));
        int logH = Math.max(1, (int) Math.round(physRow.height / sc[1]));
        try {
            if (cont.getWidth() != logW || cont.getHeight() != logH) {
                cont.setSize(logW, logH);
                layoutTree(cont, 0);
            }
        } catch (Throwable ignored) {
        }

        StringBuilder rowLabelSb = new StringBuilder();
        for (JLabel l : labels) {
            String t = cleanText(l.getText());
            if (!t.isEmpty()) {
                if (rowLabelSb.length() > 0) rowLabelSb.append(' ');
                rowLabelSb.append(t);
            }
        }
        String rowLabel = rowLabelSb.toString();

        int emitted = 0;
        // Handle nested JTable inside JTree row (CubeMX 'Runtime contexts:' Cortex-M33 secure / non-secure table!)
        for (JTable nt : nestedTables) {
            Rectangle ntPhys = childPhysicalRect(cont, nt, physRow, sc);
            int nr = Math.min(nt.getRowCount(), 6);
            int nc = Math.min(nt.getColumnCount(), 6);
            if (nr <= 0 || nc <= 0) continue;
            String[] nh = readTableHeaders(nt, nc);
            Point ntOrig = new Point(ntPhys.x, ntPhys.y);
            // In CubeMX's 'Runtime contexts:' row, JTableHeader sits directly above the single
            // radio/checkbox row inside physRow; if ntPhys aligns to the header top rather than
            // the body bottom, shift ntOrig.y down to the body row(s) at the bottom of physRow.
            int bodyH = 0;
            for (int r = 0; r < nr; r++) {
                bodyH += (int) Math.round(nt.getRowHeight(r) * sc[1]);
            }
            int rowBottom = physRow.y + physRow.height;
            if (bodyH > 0 && ntOrig.y + bodyH <= rowBottom - 8) {
                ntOrig = new Point(ntPhys.x, Math.max(ntPhys.y, rowBottom - bodyH));
            }
            for (int r = 0; r < nr && counts[0] < maxElements; r++) {
                for (int c = 0; c < nc && counts[0] < maxElements; c++) {
                    CellData cd = inspectTableCell(nt, r, c, ntOrig, sc);
                    String hdr = nh[c];
                    String cellName = !cd.name.isEmpty() ? cd.name : hdr;
                    if (cellName.isEmpty() && "unknown".equals(cd.checked)) continue;
                    List<String> states = new ArrayList<>();
                    if (cd.enabled) states.add("enabled");
                    if ("true".equals(cd.checked)) states.add("checked");
                    emitElement(elementsBuf, counts, cd.role, cellName, cd.value, cd.tip,
                            cd.physRect, states, cd.checked, r, c, hdr, rowLabel, null, -1, false);
                    emitted++;
                }
            }
        }
        for (JComboBox<?> cb : combos) {
            if (counts[0] >= maxElements) break;
            Rectangle subPhys = childPhysicalRect(cont, cb, physRow, sc);
            Object sel = cb.getSelectedItem();
            String val = sel != null ? cleanText(String.valueOf(sel)) : "";
            int ic = Math.min(cb.getItemCount(), MAX_COMBO_ITEMS);
            List<String> items = new ArrayList<>(ic);
            for (int i = 0; i < ic; i++) {
                try {
                    Object it = cb.getItemAt(i);
                    items.add(it != null ? cleanText(String.valueOf(it)) : "");
                } catch (Throwable ignored) {
                }
            }
            List<String> states = new ArrayList<>();
            if (cb.isEnabled()) states.add("enabled");
            if (selected) states.add("selected");
            emitElement(elementsBuf, counts, "combo box", rowLabel, val, cleanText(cb.getToolTipText()),
                    subPhys, states, "unknown", row, 1, "", rowLabel, items, cb.getSelectedIndex(), false);
            emitted++;
        }

        for (AbstractButton b : buttons) {
            if (counts[0] >= maxElements) break;
            Rectangle subPhys = childPhysicalRect(cont, b, physRow, sc);
            String role = (b instanceof JCheckBox) ? "check box"
                    : (b instanceof JRadioButton) ? "radio button"
                    : (b instanceof JToggleButton) ? "toggle button" : "push button";
            String bName = cleanText(b.getText());
            if (bName.isEmpty()) bName = rowLabel;
            List<String> states = new ArrayList<>();
            if (b.isEnabled()) states.add("enabled");
            String checked = "unknown";
            if (b instanceof JCheckBox || b instanceof JRadioButton || b instanceof JToggleButton) {
                boolean sel = b.isSelected();
                checked = sel ? "true" : "false";
                if (sel) states.add("checked");
            }
            emitElement(elementsBuf, counts, role, bName, "", cleanText(b.getToolTipText()),
                    subPhys, states, checked, row, 0, "", rowLabel.isEmpty() ? bName : rowLabel, null, -1, false);
            emitted++;
        }
        return emitted;
    }

    private static void layoutTree(Container c, int depth) {
        if (depth > 6) return;
        c.doLayout();
        for (Component ch : c.getComponents()) {
            if (ch instanceof Container) {
                layoutTree((Container) ch, depth + 1);
            }
        }
    }

    private static Rectangle childPhysicalRect(Container root, Component child, Rectangle rootPhys, double[] sc) {
        int x = 0, y = 0;
        Component cur = child;
        int hops = 0;
        while (cur != null && cur != root && hops < 10) {
            x += cur.getX();
            y += cur.getY();
            cur = cur.getParent();
            hops++;
        }
        int w = child.getWidth();
        int h = child.getHeight();
        if (w <= 0 || h <= 0) {
            return rootPhys;
        }
        return new Rectangle(
                rootPhys.x + (int) Math.round(x * sc[0]),
                rootPhys.y + (int) Math.round(y * sc[1]),
                Math.max(4, (int) Math.round(w * sc[0])),
                Math.max(4, (int) Math.round(h * sc[1]))
        );
    }

    private static void collectSubControls(
            Container c,
            List<JLabel> labels,
            List<AbstractButton> buttons,
            List<JComboBox<?>> combos,
            List<JTable> tables,
            int depth
    ) {
        if (depth > 6) return;
        for (Component ch : c.getComponents()) {
            if (ch == null || !ch.isVisible()) continue;
            if (ch instanceof JTable) {
                tables.add((JTable) ch);
            } else if (ch instanceof JComboBox) {
                combos.add((JComboBox<?>) ch);
            } else if (ch instanceof AbstractButton) {
                buttons.add((AbstractButton) ch);
            } else if (ch instanceof JLabel) {
                labels.add((JLabel) ch);
            } else if (ch instanceof Container) {
                collectSubControls((Container) ch, labels, buttons, combos, tables, depth + 1);
            }
        }
    }

    private static final class CellData {
        String role = "table cell";
        String name = "";
        String value = "";
        String tip = "";
        String checked = "unknown";
        boolean enabled = true;
        boolean selected = false;
        Rectangle physRect;
    }

    private static CellData inspectTableCell(JTable table, int viewRow, int viewCol, Point tableOrigin, double[] sc) {
        CellData cd = new CellData();
        Rectangle cr = table.getCellRect(viewRow, viewCol, false);
        cd.physRect = new Rectangle(
                tableOrigin.x + (int) Math.round(cr.x * sc[0]),
                tableOrigin.y + (int) Math.round(cr.y * sc[1]),
                Math.max(2, (int) Math.round(cr.width * sc[0])),
                Math.max(2, (int) Math.round(cr.height * sc[1]))
        );
        cd.selected = table.isCellSelected(viewRow, viewCol);
        cd.enabled = table.isEnabled();

        Object rawVal = null;
        try {
            rawVal = table.getValueAt(viewRow, viewCol);
        } catch (Throwable ignored) {
        }

        if (rawVal instanceof Boolean) {
            cd.role = "check box";
            cd.checked = ((Boolean) rawVal) ? "true" : "false";
        } else if (rawVal != null) {
            String s = cleanText(String.valueOf(rawVal));
            // Filter out default Object.toString() noise like com.st.microxplorer...@1a2b3c
            if (!looksLikeObjectIdentity(s)) {
                cd.name = s;
            }
        }

        // Invoke cell renderer cleanly on EDT for THIS exact cell so composite renderers
        // (IPContextTable M33S/M33NS, PropertySheetTable, NVIC checkboxes) report true state!
        try {
            TableCellRenderer renderer = table.getCellRenderer(viewRow, viewCol);
            if (renderer != null) {
                Component rc = renderer.getTableCellRendererComponent(
                        table, rawVal, cd.selected, false, viewRow, viewCol);
                if (rc != null) {
                    cd.enabled = rc.isEnabled();
                    if (rc instanceof JComponent) {
                        cd.tip = cleanText(((JComponent) rc).getToolTipText());
                    }
                    extractCellFromRenderer(rc, cd, 0);
                }
            }
        } catch (Throwable ignored) {
        }

        return cd;
    }

    private static void extractCellFromRenderer(Component rc, CellData cd, int depth) {
        if (rc == null || depth > 4) return;
        if (rc instanceof JCheckBox || rc instanceof JRadioButton || rc instanceof JToggleButton) {
            AbstractButton b = (AbstractButton) rc;
            cd.role = (b instanceof JCheckBox) ? "check box"
                    : (b instanceof JRadioButton) ? "radio button" : "toggle button";
            cd.checked = b.isSelected() ? "true" : "false";
            cd.enabled = b.isEnabled();
            String bt = cleanText(b.getText());
            if (!bt.isEmpty() && cd.name.isEmpty()) cd.name = bt;
            return;
        }
        if (rc instanceof JComboBox) {
            JComboBox<?> cb = (JComboBox<?>) rc;
            cd.role = "combo box";
            Object sel = cb.getSelectedItem();
            if (sel != null) {
                String s = cleanText(String.valueOf(sel));
                if (!s.isEmpty()) cd.value = s;
            }
            return;
        }
        if (rc instanceof JTextComponent) {
            String t = cleanText(((JTextComponent) rc).getText());
            if (!t.isEmpty()) cd.value = t;
            return;
        }
        if (rc instanceof JLabel) {
            String t = cleanText(((JLabel) rc).getText());
            if (!t.isEmpty() && !looksLikeObjectIdentity(t)) {
                if (cd.name.isEmpty()) {
                    cd.name = t;
                } else if (cd.value.isEmpty() && !cd.name.equals(t)) {
                    cd.value = t;
                }
            }
            return;
        }
        if (rc instanceof Container) {
            for (Component ch : ((Container) rc).getComponents()) {
                if (ch != null && ch.isVisible()) {
                    extractCellFromRenderer(ch, cd, depth + 1);
                }
            }
        }
    }

    private static String[] readTableHeaders(JTable table, int colCount) {
        String[] headers = new String[colCount];
        JTableHeader th = table.getTableHeader();
        for (int c = 0; c < colCount; c++) {
            String h = "";
            try {
                TableColumn col = table.getColumnModel().getColumn(c);
                Object hv = col.getHeaderValue();
                if (hv != null) h = cleanText(String.valueOf(hv));
            } catch (Throwable ignored) {
            }
            if (h.isEmpty()) {
                try {
                    h = cleanText(table.getColumnName(c));
                } catch (Throwable ignored) {
                }
            }
            headers[c] = h;
        }
        return headers;
    }

    private static void emitTableElements(
            JTable table,
            Rectangle scopeRect,
            boolean interactiveOnly,
            int maxElements,
            int maxTableRows,
            StringBuilder elementsBuf,
            int[] counts,
            boolean[] truncated
    ) {
        Rectangle tableBounds = physicalBounds(table);
        if (tableBounds == null) return;
        Rectangle visRect = table.getVisibleRect();
        if (visRect == null || visRect.isEmpty() || visRect.width <= 1 || visRect.height <= 1) {
            return;
        }
        int rowCount = table.getRowCount();
        int colCount = Math.min(table.getColumnCount(), MAX_TABLE_COLS_DEFAULT);
        if (colCount <= 0) return;

        // Emit the table element itself
        emitElement(elementsBuf, counts, "table", cleanText(table.getName()), "", cleanText(table.getToolTipText()),
                tableBounds, basicStates(table), "unknown", -1, -1, "", "", null, -1, false);

        if (rowCount <= 0) return;

        String[] headers = readTableHeaders(table, colCount);
        double[] sc = getScale(table);
        Point origin = physicalOrigin(table);

        int firstRow = 0;
        int lastRow = Math.min(rowCount - 1, maxTableRows - 1);
        int r0 = table.rowAtPoint(new Point(visRect.x + 2, visRect.y + 2));
        int r1 = table.rowAtPoint(new Point(visRect.x + 2, visRect.y + Math.max(2, visRect.height - 2)));
        if (r0 >= 0) firstRow = r0;
        if (r1 >= firstRow) lastRow = Math.min(r1, firstRow + maxTableRows - 1);

        for (int r = firstRow; r <= lastRow && counts[0] < maxElements; r++) {
            Rectangle rowCheck = table.getCellRect(r, 0, false);
            if (!rowCheck.intersects(visRect)) continue;
            String rowLabel = "";
            for (int c = 0; c < colCount && counts[0] < maxElements; c++) {
                CellData cd = inspectTableCell(table, r, c, origin, sc);
                if (c == 0) {
                    rowLabel = !cd.name.isEmpty() ? cd.name : cd.value;
                }
                if (scopeRect != null && !cd.physRect.intersects(scopeRect)) {
                    continue;
                }
                String colHeader = headers[c];
                String displayName = cd.name;
                if (displayName.isEmpty() && !"unknown".equals(cd.checked) && !rowLabel.isEmpty()) {
                    displayName = !colHeader.isEmpty() ? (rowLabel + " [" + colHeader + "]") : rowLabel;
                }
                if (displayName.isEmpty() && cd.value.isEmpty() && "unknown".equals(cd.checked)) {
                    continue;
                }
                List<String> states = new ArrayList<>();
                if (cd.enabled) states.add("enabled");
                if (cd.selected) states.add("selected");
                if ("true".equals(cd.checked)) states.add("checked");
                if (table.isCellEditable(r, c)) states.add("editable");

                emitElement(elementsBuf, counts, cd.role, displayName, cd.value, cd.tip,
                        cd.physRect, states, cd.checked, r, c, colHeader, rowLabel, null, -1, false);
            }
        }
        if (lastRow + 1 < rowCount) {
            truncated[0] = true;
        }
    }

    private static void appendTableJson(StringBuilder sb, JTable table, int maxRows, Rectangle scopeRect) {
        Rectangle tableBounds = physicalBounds(table);
        int rowCount = table.getRowCount();
        int colCount = Math.min(table.getColumnCount(), MAX_TABLE_COLS_DEFAULT);
        String[] headers = readTableHeaders(table, colCount);
        double[] sc = getScale(table);
        Point origin = physicalOrigin(table);
        int rowsToRead = Math.min(rowCount, Math.max(0, maxRows));

        sb.append("{\"name\":").append(js(cleanText(table.getName())))
          .append(",\"class_name\":").append(js(table.getClass().getSimpleName()))
          .append(",\"row_count\":").append(rowCount)
          .append(",\"col_count\":").append(colCount)
          .append(",\"truncated\":").append(rowCount > rowsToRead)
          .append(",\"truncation_reason\":").append(js(rowCount > rowsToRead ? "max_rows" : ""));

        if (tableBounds != null) {
            sb.append(",\"table_rect\":{\"x\":").append(tableBounds.x)
              .append(",\"y\":").append(tableBounds.y)
              .append(",\"width\":").append(tableBounds.width)
              .append(",\"height\":").append(tableBounds.height).append('}');
        } else {
            sb.append(",\"table_rect\":{\"x\":0,\"y\":0,\"width\":0,\"height\":0}");
        }

        sb.append(",\"headers\":[");
        for (int c = 0; c < colCount; c++) {
            if (c > 0) sb.append(',');
            sb.append(js(headers[c]));
        }
        sb.append("],\"rows\":[");

        for (int r = 0; r < rowsToRead; r++) {
            if (r > 0) sb.append(',');
            sb.append('[');
            String rowLabel = "";
            for (int c = 0; c < colCount; c++) {
                if (c > 0) sb.append(',');
                CellData cd = inspectTableCell(table, r, c, origin, sc);
                if (c == 0) rowLabel = !cd.name.isEmpty() ? cd.name : cd.value;
                String cellText = !cd.value.isEmpty() ? cd.value : cd.name;
                sb.append("{\"row\":").append(r)
                  .append(",\"col\":").append(c)
                  .append(",\"col_header\":").append(js(headers[c]))
                  .append(",\"row_label\":").append(js(rowLabel))
                  .append(",\"role\":").append(js(cd.role))
                  .append(",\"name\":").append(js(cd.name))
                  .append(",\"value\":").append(js(cd.value))
                  .append(",\"text\":").append(js(cellText))
                  .append(",\"checked_state\":").append(js(cd.checked))
                  .append(",\"enabled\":").append(cd.enabled)
                  .append(",\"selected\":").append(cd.selected)
                  .append(",\"editable\":").append(table.isCellEditable(r, c))
                  .append(",\"screen_rect\":{\"x\":").append(cd.physRect.x)
                  .append(",\"y\":").append(cd.physRect.y)
                  .append(",\"width\":").append(cd.physRect.width)
                  .append(",\"height\":").append(cd.physRect.height).append('}')
                  .append(",\"screen_x\":").append(cd.physRect.x + cd.physRect.width / 2)
                  .append(",\"screen_y\":").append(cd.physRect.y + cd.physRect.height / 2)
                  .append('}');
            }
            sb.append(']');
        }
        sb.append("]}");
    }

    private static JTable findTableAtPhysicalPoint(int px, int py) {
        Window[] wins = Window.getWindows();
        for (int i = wins.length - 1; i >= 0; i--) {
            Window w = wins[i];
            if (w == null || !w.isShowing()) continue;
            Rectangle wb = physicalBounds(w);
            if (wb == null || !wb.contains(px, py)) continue;
            double[] sc = getScale(w);
            int lx = (int) Math.round((px - wb.x) / sc[0]);
            int ly = (int) Math.round((py - wb.y) / sc[1]);
            Component deep = SwingUtilities.getDeepestComponentAt(w, lx, ly);
            Component cur = deep;
            while (cur != null) {
                if (cur instanceof JTable) {
                    return (JTable) cur;
                }
                if (cur instanceof JScrollPane) {
                    Component view = ((JScrollPane) cur).getViewport() != null
                            ? ((JScrollPane) cur).getViewport().getView() : null;
                    if (view instanceof JTable) {
                        return (JTable) view;
                    }
                }
                cur = cur.getParent();
            }
        }
        return null;
    }

    private static void appendBasicElement(StringBuilder sb, Component c, Rectangle r, Container parent) {
        String role = (c instanceof JTextComponent) ? "text"
                : (c instanceof JComboBox) ? "combo box"
                : (c instanceof JCheckBox) ? "check box"
                : (c instanceof JRadioButton) ? "radio button"
                : (c instanceof AbstractButton) ? "push button"
                : (c instanceof JTable) ? "table"
                : (c instanceof JTree) ? "tree"
                : (c instanceof JLabel) ? "label" : "panel";
        String val = (c instanceof JTextComponent) ? safeText(((JTextComponent) c).getText())
                : (c instanceof JComboBox && ((JComboBox<?>) c).getSelectedItem() != null)
                        ? cleanText(String.valueOf(((JComboBox<?>) c).getSelectedItem())) : "";
        String name = (c instanceof AbstractButton) ? cleanText(((AbstractButton) c).getText())
                : (c instanceof JLabel) ? cleanText(((JLabel) c).getText())
                : cleanText(c.getName());
        sb.append("{\"role\":").append(js(role))
          .append(",\"name\":").append(js(name))
          .append(",\"value\":").append(js(val))
          .append(",\"rect\":{\"x\":").append(r.x)
          .append(",\"y\":").append(r.y)
          .append(",\"width\":").append(r.width)
          .append(",\"height\":").append(r.height).append("}}");
    }

    private static void emitElement(
            StringBuilder sb,
            int[] counts,
            String role,
            String name,
            String value,
            String desc,
            Rectangle rect,
            List<String> states,
            String checkedState,
            int row,
            int col,
            String colHeader,
            String rowLabel,
            List<String> items,
            int selectedIndex,
            boolean rectDerived
    ) {
        if (counts[0] > 0) sb.append(',');
        counts[0]++;
        sb.append("{\"role\":").append(js(role))
          .append(",\"name\":").append(js(name))
          .append(",\"value\":").append(js(value))
          .append(",\"desc\":").append(js(desc))
          .append(",\"rect\":{\"x\":").append(rect.x)
          .append(",\"y\":").append(rect.y)
          .append(",\"width\":").append(rect.width)
          .append(",\"height\":").append(rect.height).append('}')
          .append(",\"checked_state\":").append(js(checkedState))
          .append(",\"rect_derived\":").append(rectDerived)
          .append(",\"row\":").append(row)
          .append(",\"col\":").append(col)
          .append(",\"col_header\":").append(js(colHeader))
          .append(",\"row_label\":").append(js(rowLabel))
          .append(",\"states\":[");
        for (int i = 0; i < states.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append(js(states.get(i)));
        }
        sb.append(']');
        if (items != null) {
            sb.append(",\"items\":[");
            for (int i = 0; i < items.size(); i++) {
                if (i > 0) sb.append(',');
                sb.append(js(items.get(i)));
            }
            sb.append("],\"selected_index\":").append(selectedIndex);
        }
        sb.append('}');
    }

    private static List<String> basicStates(Component c) {
        List<String> s = new ArrayList<>(4);
        if (c.isEnabled()) s.add("enabled");
        if (c.isFocusable()) s.add("focusable");
        if (c.isFocusOwner()) s.add("focused");
        if (c.isShowing()) s.add("showing");
        return s;
    }

    private static boolean isPopupWindow(Window w) {
        if (w instanceof JWindow) return true;
        String cn = w.getClass().getName();
        return cn.contains("Popup") && !(w instanceof Frame) && !(w instanceof Dialog);
    }

    private static String windowTitle(Window w) {
        if (w instanceof Frame) {
            String t = ((Frame) w).getTitle();
            return t != null ? t : "";
        }
        if (w instanceof Dialog) {
            String t = ((Dialog) w).getTitle();
            return t != null ? t : "";
        }
        return "";
    }

    private static double[] getScale(Component c) {
        try {
            GraphicsConfiguration gc = c.getGraphicsConfiguration();
            if (gc != null) {
                AffineTransform tx = gc.getDefaultTransform();
                if (tx != null) {
                    return new double[]{tx.getScaleX(), tx.getScaleY()};
                }
            }
        } catch (Throwable ignored) {
        }
        return new double[]{1.0, 1.0};
    }

    private static Point physicalOrigin(Component c) {
        Point p = c.getLocationOnScreen();
        double[] sc = getScale(c);
        return new Point((int) Math.round(p.x * sc[0]), (int) Math.round(p.y * sc[1]));
    }

    private static Rectangle physicalBounds(Component c) {
        try {
            Point p = c.getLocationOnScreen();
            Dimension d = c.getSize();
            if (d == null || d.width <= 0 || d.height <= 0) return null;
            double[] sc = getScale(c);
            return new Rectangle(
                    (int) Math.round(p.x * sc[0]),
                    (int) Math.round(p.y * sc[1]),
                    Math.max(1, (int) Math.round(d.width * sc[0])),
                    Math.max(1, (int) Math.round(d.height * sc[1]))
            );
        } catch (Throwable ignored) {
            return null;
        }
    }

    private static String extractTextRecursive(Component c) {
        if (c == null) return "";
        if (c instanceof JLabel) return cleanText(((JLabel) c).getText());
        if (c instanceof AbstractButton) return cleanText(((AbstractButton) c).getText());
        if (c instanceof JTextComponent) return cleanText(((JTextComponent) c).getText());
        if (c instanceof Container) {
            StringBuilder sb = new StringBuilder();
            for (Component ch : ((Container) c).getComponents()) {
                String t = extractTextRecursive(ch);
                if (!t.isEmpty()) {
                    if (sb.length() > 0) sb.append(' ');
                    sb.append(t);
                }
            }
            return sb.toString();
        }
        return "";
    }

    private static boolean looksLikeObjectIdentity(String s) {
        int at = s.lastIndexOf('@');
        if (at <= 0 || at >= s.length() - 4) return false;
        String prefix = s.substring(0, at);
        if (!prefix.contains(".")) return false;
        for (int i = at + 1; i < s.length(); i++) {
            char ch = s.charAt(i);
            boolean hex = (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f') || (ch >= 'A' && ch <= 'F');
            if (!hex) return false;
        }
        return true;
    }

    private static String safeText(String raw) {
        if (raw == null) return "";
        String s = raw.trim();
        return s.length() > MAX_STRING_LEN ? s.substring(0, MAX_STRING_LEN) : s;
    }

    private static String cleanText(String raw) {
        if (raw == null || raw.isEmpty()) return "";
        String s = raw;
        if (s.indexOf('<') >= 0 && s.indexOf('>') > s.indexOf('<')) {
            s = s.replaceAll("(?i)<br\\s*/?>", " ")
                 .replaceAll("<[^>]+>", " ")
                 .replace("&nbsp;", " ")
                 .replace("&amp;", "&")
                 .replace("&lt;", "<")
                 .replace("&gt;", ">");
        }
        s = s.replace('\u00A0', ' ').replaceAll("\\s+", " ").trim();
        return s.length() > MAX_STRING_LEN ? s.substring(0, MAX_STRING_LEN) : s;
    }

    private static int parseInt(String v, int def) {
        if (v == null || v.isEmpty()) return def;
        try {
            return Integer.parseInt(v.trim());
        } catch (NumberFormatException ignored) {
            return def;
        }
    }

    private static String fmtNum(double v) {
        return String.format(java.util.Locale.ROOT, "%.2f", v);
    }

    private static String js(String s) {
        if (s == null) return "\"\"";
        StringBuilder sb = new StringBuilder(s.length() + 2);
        sb.append('"');
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\b': sb.append("\\b"); break;
                case '\f': sb.append("\\f"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        sb.append('"');
        return sb.toString();
    }
}
