#include <fcntl.h>
#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
int main(int c, char **v){
  int fd=open(v[1],O_RDWR|O_SYNC|O_CLOEXEC); if(fd<0){perror("open");return 1;}
  volatile uint32_t *p=mmap(0,0x1000,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0xfe200000); if(p==MAP_FAILED){perror("mmap");return 2;}
  printf("read %x\n",p[0x34/4]); p[0x1c/4]=0x1234; printf("wrote\n"); return 0; }
