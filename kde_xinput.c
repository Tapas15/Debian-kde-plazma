#define _POSIX_C_SOURCE 200809L
#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <X11/Xlib.h>
#include <X11/extensions/XTest.h>
#include <xdo.h>

static int usage(void){
    fprintf(stderr, "usage: kde_xinput move X Y | click X Y BTN | mousedown BTN | mouseup BTN | key KEY | type TEXT | focus WID [EXPECT_NAME]\n");
    return 2;
}

static int valid_key(const char *s){
    if(!s || !*s) return 0;
    for(const unsigned char *p=(const unsigned char*)s; *p; ++p){
        if(!(isalnum(*p) || *p=='_' || *p=='+' || *p=='-')) return 0;
    }
    return 1;
}

static int focus_window(xdo_t *x, Display *dpy, Window w, const char *expect){
    if(expect && *expect){
        unsigned char *n = NULL;
        int nret = 0;
        int ntype = 0;
        xdo_get_window_name(x, w, &n, &nret, &ntype);
        int ok = (n && nret > 0 && strstr((const char*)n, expect) != NULL);
        if(n) free(n);
        if(!ok){ fprintf(stderr, "focus guard failed\n"); return 10; }
    }
    xdo_activate_window(x, w);
    xdo_wait_for_window_active(x, w, 1);
    XSync(dpy, False);
    return 0;
}

int main(int argc, char**argv){
    if(argc < 2) return usage();
    const char* cmd = argv[1];
    const char* disp = getenv("DISPLAY");
    if(!disp || !*disp) disp = ":1";
    Display* dpy = XOpenDisplay(disp);
    if(!dpy){ fprintf(stderr, "no display\n"); return 3; }
    xdo_t* x = xdo_new_with_opened_display(dpy, NULL, 0);
    if(!x){ fprintf(stderr, "no xdo\n"); return 4; }
    int rc = 0;
    if(strcmp(cmd,"move")==0 && argc==4){
        int X=atoi(argv[2]), Y=atoi(argv[3]);
        xdo_move_mouse(x, X, Y, 0); XSync(dpy, False);
    } else if(strcmp(cmd,"click")==0 && argc==5){
        int X=atoi(argv[2]), Y=atoi(argv[3]), b=atoi(argv[4]);
        if(b < 1 || b > 9){ fprintf(stderr, "bad button\n"); rc = 2; }
        else { xdo_move_mouse(x, X, Y, 0); XSync(dpy, False); xdo_click_window(x, CURRENTWINDOW, b); XSync(dpy, False); }
    } else if(strcmp(cmd,"mousedown")==0 && argc==3){
        int b=atoi(argv[2]); if(b<1||b>9){fprintf(stderr,"bad button\n"); rc=2;} else {xdo_mouse_down(x, CURRENTWINDOW, b); XSync(dpy, False);}
    } else if(strcmp(cmd,"mouseup")==0 && argc==3){
        int b=atoi(argv[2]); if(b<1||b>9){fprintf(stderr,"bad button\n"); rc=2;} else {xdo_mouse_up(x, CURRENTWINDOW, b); XSync(dpy, False);}
    } else if(strcmp(cmd,"key")==0 && (argc==3 || argc==4)){
        if(!valid_key(argv[2])){ fprintf(stderr, "bad key\n"); rc = 2; }
        else {
            if(argc==4){ Window w=(Window)strtoull(argv[3], NULL, 0); rc = focus_window(x,dpy,w,NULL); }
            if(rc==0){ xdo_send_keysequence_window(x, CURRENTWINDOW, argv[2], 12000); XSync(dpy, False); }
        }
    } else if(strcmp(cmd,"type")==0 && argc==3){
        xdo_enter_text_window(x, CURRENTWINDOW, argv[2], 12000); XSync(dpy, False);
    } else if(strcmp(cmd,"focus")==0 && (argc==3 || argc==4)){
        Window w = (Window)strtoull(argv[2], NULL, 0);
        rc = focus_window(x, dpy, w, argc==4 ? argv[3] : NULL);
    } else rc = usage();
    xdo_free(x);
    return rc;
}
